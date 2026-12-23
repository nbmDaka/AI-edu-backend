from io import BytesIO
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.education.models import Course, LearningTrack, Lesson, Module
from apps.mediafiles.models import MediaFile
from apps.mediafiles.video import MAX_VIDEO_BYTES, VIDEO_PART_BYTES


class LectureVideoTests(TestCase):
    uploads_url = '/api/v1/media/videos/uploads/'
    mp4 = b'\x00\x00\x00\x14ftypisom' + bytes(range(40))

    @classmethod
    def setUpTestData(cls):
        track = LearningTrack.objects.create(title='Track', is_published=True)
        course = Course.objects.create(title='Course', learning_track=track, is_published=True)
        module = Module.objects.create(title='Module', course=course, is_published=True)
        cls.lesson = Lesson.objects.create(title='Lecture', module=module, status='PUBLISHED')
        cls.admin = User.objects.create_user('admin@example.test', role='ADMIN')
        cls.student = User.objects.create_user('student@example.test', learning_track=track)
        cls.other = User.objects.create_user('other@example.test', learning_track=track, course_access_mode='CUSTOM')

    def setUp(self):
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(self.admin)
        self.student_client = APIClient()
        self.student_client.force_authenticate(self.student)
        self.s3 = Mock()
        self.location = {'Bucket': 'private', 'Key': 'test.mp4'}
        store = patch('apps.mediafiles.video_views.video_storage', return_value=(self.s3, self.location))
        self.addCleanup(store.stop)
        store.start()
        self.s3.create_multipart_upload.return_value = {'UploadId': 'multipart-1'}

    def start(self, size):
        response = self.admin_client.post(self.uploads_url, {'name': 'Lecture.MP4', 'size': size}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        session = response.data
        return session['id'], f"{self.uploads_url}{session['id']}/", {'token': session['token']}

    def put_part(self, path, token, part, data):
        return self.admin_client.put(f'{path}{part}/', {**token, 'file': SimpleUploadedFile('video.part', data)}, format='multipart')

    def test_upload_publish_and_stream_ranges_with_lesson_permissions(self):
        media_id, path, token = self.start(len(self.mp4))
        stream = f'/api/v1/media/videos/{media_id}/'
        self.assertEqual(self.admin_client.head(stream).status_code, 404)
        self.assertEqual(self.put_part(path, token, 1, self.mp4).status_code, 204)
        self.s3.list_parts.return_value = {'Parts': [{'PartNumber': 1, 'Size': len(self.mp4), 'ETag': 'part-etag'}]}
        for _ in range(2):
            finish = self.admin_client.post(path, token, format='json')
            self.assertEqual(finish.status_code, 200, finish.data)
            self.assertEqual(finish.data, {'id': media_id, 'name': 'Lecture.MP4', 'url': stream})
        self.s3.complete_multipart_upload.assert_called_once_with(**self.location, UploadId='multipart-1',
            MultipartUpload={'Parts': [{'PartNumber': 1, 'ETag': 'part-etag'}]})

        lesson = f'/api/v1/lessons/{self.lesson.short_id}/'
        block = {'type': 'VIDEO', 'media': media_id, 'position': 0, 'content': 'Lecture.MP4'}
        save = self.admin_client.put(f'{lesson}draft/', {'blocks': [block]}, format='json')
        self.assertEqual(save.status_code, 200, save.data)
        self.assertEqual(self.admin_client.get(f'{lesson}draft/').data['blocks'][0]['media_url'], stream)
        self.assertEqual(self.student_client.get(stream).status_code, 404)
        self.assertEqual(self.admin_client.head(stream).status_code, 200)
        self.assertEqual(self.admin_client.post(f'{lesson}draft/', {}, format='json').status_code, 200)
        self.assertEqual(self.student_client.get(f'{lesson}blocks/').data[0]['media_url'], stream)
        other_client = APIClient()
        other_client.force_authenticate(self.other)
        self.assertEqual(other_client.get(stream).status_code, 404)
        self.assertEqual(APIClient().head(stream).status_code, 403)

        head = self.student_client.head(stream)
        self.assertEqual(head['Content-Length'], str(len(self.mp4)))
        self.assertEqual(head['Accept-Ranges'], 'bytes')
        self.assertEqual(head['Cache-Control'], 'private, no-store')
        invalid = self.student_client.get(stream, headers={'Range': 'bytes=1000-'})
        self.assertEqual(invalid.status_code, 416)
        self.assertEqual(invalid['Content-Range'], f'bytes */{len(self.mp4)}')
        self.s3.get_object.assert_not_called()

        for value, start, end in (('bytes=4-7', 4, 7), ('bytes=0-', 0, len(self.mp4) - 1),
                                  ('bytes=-5', len(self.mp4) - 5, len(self.mp4) - 1)):
            with self.subTest(range=value):
                data = self.mp4[start:end + 1]
                raw = BytesIO(data)
                self.s3.get_object.return_value = {'Body': StreamingBody(raw, len(data))}
                response = self.student_client.get(stream, headers={'Range': value})
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response['Content-Type'], 'video/mp4')
                self.assertEqual(response['Content-Range'], f'bytes {start}-{end}/{len(self.mp4)}')
                self.assertEqual(response['Content-Length'], str(len(data)))
                # The test client closes a streaming response once it is fully consumed. An explicit
                # response.close() would re-send request_finished with close_old_connections connected
                # and, on PostgreSQL, close the connection inside TestCase's atomic block.
                self.assertEqual(b''.join(response.streaming_content), data)
                self.assertTrue(raw.closed)
                self.s3.get_object.assert_called_with(**self.location, Range=f'bytes={start}-{end}')

    def test_rejects_invalid_files_and_incomplete_uploads_and_can_cancel(self):
        payload = {'name': 'x.mp4', 'size': MAX_VIDEO_BYTES + 1}
        self.assertEqual(self.student_client.post(self.uploads_url, payload, format='json').status_code, 403)
        self.assertEqual(self.admin_client.post(self.uploads_url, payload, format='json').status_code, 400)
        media_id, path, token = self.start(VIDEO_PART_BYTES + len(self.mp4))
        self.assertEqual(self.put_part(path, token, 1, self.mp4).status_code, 400)
        self.assertEqual(self.put_part(path, token, 1, bytes(VIDEO_PART_BYTES)).status_code, 400)
        self.assertEqual(self.put_part(path, {'token': 'invalid'}, 2, self.mp4).status_code, 404)
        self.s3.upload_part.assert_not_called()
        self.assertEqual(self.put_part(path, token, 2, self.mp4).status_code, 204)
        self.s3.list_parts.return_value = {'Parts': [{'PartNumber': 2, 'Size': len(self.mp4), 'ETag': 'part-etag'}]}
        self.assertEqual(self.admin_client.post(path, token, format='json').status_code, 400)
        self.s3.complete_multipart_upload.assert_not_called()
        self.assertEqual(self.admin_client.put(path, token, format='json').status_code, 204)
        self.s3.abort_multipart_upload.assert_called_once_with(**self.location, UploadId='multipart-1')
        self.assertFalse(MediaFile.objects.filter(pk=media_id).exists())

    def test_recovers_when_minio_completed_before_database_commit(self):
        media_id, path, token = self.start(len(self.mp4))
        self.s3.list_parts.side_effect = ClientError({'Error': {'Code': 'NoSuchUpload'}}, 'ListParts')
        self.s3.head_object.return_value = {'ContentLength': len(self.mp4)}
        self.assertEqual(self.admin_client.post(path, token, format='json').status_code, 200)
        self.assertTrue(MediaFile.objects.get(pk=media_id).file.name.startswith('lecture-videos/'))
