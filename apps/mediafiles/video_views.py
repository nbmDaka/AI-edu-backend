import logging
from pathlib import Path
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from django.core import signing
from django.db import transaction
from django.http import FileResponse, HttpResponse
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.education.access import can_access_lesson
from apps.lessons.models import LessonBlock
from common.permissions import IsPlatformAdmin, is_admin
from .models import MediaFile
from .video import (
    MAX_VIDEO_BYTES, VIDEO_PART_BYTES, VIDEO_TYPES, VIDEO_UPLOAD_TTL,
    byte_range, has_video_header, video_name, video_storage, video_url,
)

logger = logging.getLogger(__name__)
UPLOAD_SALT = 'mediafiles.lecture-video'


class VideoStorageUnavailable(APIException):
    status_code = 503
    default_detail = 'Хранилище видео временно недоступно'


def get_storage(filename):
    storage = video_storage(filename)
    if storage is None:
        raise VideoStorageUnavailable()
    return storage


def storage_error(error):
    logger.warning('Lecture video storage operation failed', exc_info=error)
    return VideoStorageUnavailable()


class StartVideoUploadSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=1024)
    size = serializers.IntegerField(min_value=12, max_value=MAX_VIDEO_BYTES)


class StartVideoUploadView(GenericAPIView):
    permission_classes = [IsPlatformAdmin]
    parser_classes = [JSONParser]
    serializer_class = StartVideoUploadSerializer

    @extend_schema(operation_id='start_lecture_video_upload', responses={201: inline_serializer('VideoUpload', fields={
        'id': serializers.IntegerField(), 'token': serializers.CharField(), 'part_size': serializers.IntegerField(),
    })})
    def post(self, request):
        data = self.get_serializer(data=request.data)
        data.is_valid(raise_exception=True)
        name = video_name(data.validated_data['name'])
        extension = Path(name).suffix.lower()
        if extension not in VIDEO_TYPES:
            raise ValidationError({'file': 'Выберите видео MP4 или WebM'})
        content_type = VIDEO_TYPES[extension]
        filename = f'lecture-videos/{uuid4().hex}{extension}'
        client, location = get_storage(filename)
        try:
            upload_id = client.create_multipart_upload(**location, ContentType=content_type)['UploadId']
        except (ClientError, BotoCoreError) as error:
            raise storage_error(error) from error
        media = MediaFile.objects.create(original_name=name, content_type=content_type,
                                         size=data.validated_data['size'], uploaded_by=request.user)
        token = signing.dumps({'media': media.pk, 'file': filename, 'upload': upload_id}, salt=UPLOAD_SALT)
        return Response({'id': media.pk, 'token': token, 'part_size': VIDEO_PART_BYTES}, status=201)


class VideoUploadTokenSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=2048)


class VideoPartSerializer(VideoUploadTokenSerializer):
    file = serializers.FileField(max_length=255)


class VideoUploadView(GenericAPIView):
    permission_classes = [IsPlatformAdmin]
    serializer_class = VideoUploadTokenSerializer
    parser_classes = [JSONParser]

    def get_upload(self, request, pk, *, lock=False):
        data = self.get_serializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            upload = signing.loads(data.validated_data['token'], salt=UPLOAD_SALT, max_age=VIDEO_UPLOAD_TTL)
        except signing.BadSignature as error:
            raise NotFound() from error
        if upload['media'] != pk:
            raise NotFound()
        media = MediaFile.objects.select_for_update() if lock else MediaFile.objects.all()
        media = media.filter(pk=pk, uploaded_by=request.user, content_type__in=VIDEO_TYPES.values()).first()
        if media is None:
            raise NotFound()
        return media, upload


class VideoPartView(VideoUploadView):
    serializer_class = VideoPartSerializer
    parser_classes = [MultiPartParser]

    @extend_schema(operation_id='upload_lecture_video_part', responses={204: None})
    def put(self, request, pk, part):
        media, upload = self.get_upload(request, pk)
        if media.file:
            raise ValidationError('Загрузка уже завершена')
        file = request.FILES['file']
        remaining = media.size - (part - 1) * VIDEO_PART_BYTES
        if part < 1 or remaining <= 0 or file.size != min(VIDEO_PART_BYTES, remaining):
            raise ValidationError({'file': 'Некорректный размер части видео'})
        if part == 1 and not has_video_header(file, media.content_type):
            raise ValidationError({'file': 'Файл не распознан как видео MP4 или WebM'})
        client, location = get_storage(upload['file'])
        try:
            client.upload_part(**location, UploadId=upload['upload'], PartNumber=part,
                               Body=file.file, ContentLength=file.size)
        except ClientError as error:
            if error.response['Error']['Code'] == 'NoSuchUpload':
                raise NotFound() from error
            raise storage_error(error) from error
        except BotoCoreError as error:
            raise storage_error(error) from error
        return Response(status=204)


class FinishVideoUploadView(VideoUploadView):
    @extend_schema(operation_id='complete_lecture_video_upload', responses={200: inline_serializer('UploadedVideo', fields={
        'id': serializers.IntegerField(), 'name': serializers.CharField(), 'url': serializers.CharField(),
    })})
    @transaction.atomic
    def post(self, request, pk):
        media, upload = self.get_upload(request, pk, lock=True)
        if not media.file:
            client, location = get_storage(upload['file'])
            self.complete(client, location, upload['upload'], media.size)
            media.file.name = upload['file']
            media.save(update_fields=['file'])
        return Response({'id': media.pk, 'name': media.original_name, 'url': video_url(media.pk)})

    @staticmethod
    def complete(client, location, upload_id, size):
        try:
            parts = client.list_parts(**location, UploadId=upload_id).get('Parts', [])
            expected = [(index, min(VIDEO_PART_BYTES, size - offset))
                        for index, offset in enumerate(range(0, size, VIDEO_PART_BYTES), 1)]
            if [(part['PartNumber'], part['Size']) for part in parts] != expected:
                raise ValidationError('Загружены не все части видео')
            client.complete_multipart_upload(**location, UploadId=upload_id, MultipartUpload={
                'Parts': [{'PartNumber': part['PartNumber'], 'ETag': part['ETag']} for part in parts],
            })
        except ClientError as error:
            if error.response['Error']['Code'] == 'NoSuchUpload':
                # MinIO may have committed the object before a lost response or rolled-back DB transaction.
                try:
                    if client.head_object(**location)['ContentLength'] == size:
                        return
                except ClientError as head_error:
                    if head_error.response['Error']['Code'] in ('404', 'NoSuchKey', 'NotFound'):
                        raise NotFound() from head_error
                    raise storage_error(head_error) from head_error
                except BotoCoreError as head_error:
                    raise storage_error(head_error) from head_error
            raise storage_error(error) from error
        except BotoCoreError as error:
            raise storage_error(error) from error

    @extend_schema(operation_id='cancel_lecture_video_upload', responses={204: None})
    @transaction.atomic
    def put(self, request, pk):
        media, upload = self.get_upload(request, pk, lock=True)
        if not media.file:
            client, location = get_storage(upload['file'])
            try:
                try:
                    client.abort_multipart_upload(**location, UploadId=upload['upload'])
                except ClientError as error:
                    if error.response['Error']['Code'] != 'NoSuchUpload':
                        raise
                    client.delete_object(**location)
            except (ClientError, BotoCoreError) as error:
                raise storage_error(error) from error
            media.delete()
        return Response(status=204)


class LectureVideoView(GenericAPIView):
    def get_video(self, request, pk):
        media = MediaFile.objects.filter(pk=pk, content_type__in=VIDEO_TYPES.values()).exclude(file='').first()
        if not media:
            raise NotFound()
        if not is_admin(request.user):
            references = LessonBlock.objects.filter(type=LessonBlock.Type.VIDEO, media=media,
                lesson__status='PUBLISHED', lesson__deleted_at__isnull=True,
                lesson__module__course__learning_track_id=request.user.learning_track_id,
            ).select_related('lesson__module__course__learning_track')
            if not any(can_access_lesson(request.user, block.lesson) for block in references):
                raise NotFound()
        return media

    @staticmethod
    def response_headers(media):
        return {'Accept-Ranges': 'bytes', 'Cache-Control': 'private, no-store', 'Content-Length': str(media.size)}

    @extend_schema(responses={200: OpenApiTypes.BINARY})
    def head(self, request, pk):
        media = self.get_video(request, pk)
        return HttpResponse(content_type=media.content_type, headers=self.response_headers(media))

    @extend_schema(parameters=[OpenApiParameter('Range', str, OpenApiParameter.HEADER)],
                   responses={200: OpenApiTypes.BINARY, 206: OpenApiTypes.BINARY, 416: None})
    def get(self, request, pk):
        media = self.get_video(request, pk)
        headers = self.response_headers(media)
        requested_range = request.headers.get('Range')
        params = {}
        # The URL is stable, but the stream has no If-Range validator. Serve the complete representation in that case.
        if (requested_range and requested_range.lower().startswith('bytes=')
                and ',' not in requested_range and not request.headers.get('If-Range')):
            try:
                start, end = byte_range(requested_range, media.size)
            except ValueError:
                headers.update({'Content-Range': f'bytes */{media.size}', 'Content-Length': '0'})
                return HttpResponse(status=416, headers=headers)
            headers.update({'Content-Range': f'bytes {start}-{end}/{media.size}', 'Content-Length': str(end - start + 1)})
            params['Range'] = f'bytes={start}-{end}'
        client, location = get_storage(media.file.name)
        try:
            body = client.get_object(**location, **params)['Body']
        except ClientError as error:
            if error.response['Error']['Code'] in ('NoSuchKey', '404', 'NotFound'):
                raise NotFound() from error
            raise storage_error(error) from error
        except BotoCoreError as error:
            raise storage_error(error) from error
        response = FileResponse(body, status=206 if params else 200, content_type=media.content_type, headers=headers)
        response.block_size = 256 * 1024
        return response
