from rest_framework import serializers
from apps.mediafiles.video import VIDEO_TYPES, video_url
from .models import LessonBlock


class AttachmentSerializer(serializers.Serializer):
    media = serializers.IntegerField()
    name = serializers.CharField()
    size = serializers.IntegerField()
    url = serializers.CharField()

class BlockSerializer(serializers.ModelSerializer):
    media_url = serializers.SerializerMethodField()
    class Meta:
        model = LessonBlock
        fields = ['id', 'type', 'position', 'content', 'media', 'media_url', 'config']
        read_only_fields = ['id', 'media_url']
    def get_media_url(self, obj) -> str | None:
        if obj.type == LessonBlock.Type.VIDEO and obj.media_id:
            return video_url(obj.media_id)
        return f'/api/v1/media/{obj.media_id}/' if obj.media_id else None
    def validate(self, data):
        kind = data.get('type')
        if kind == 'TEXT' and (not data.get('content', '').strip() or data.get('media')):
            raise serializers.ValidationError('TEXT требует текст без изображения')
        media = data.get('media')
        if kind == 'IMAGE' and (not media or media.content_type in VIDEO_TYPES.values()):
            raise serializers.ValidationError('IMAGE требует изображение')
        if kind == 'VIDEO' and (not media or not media.file or media.content_type not in VIDEO_TYPES.values()):
            raise serializers.ValidationError('VIDEO требует загруженный видеофайл')
        if len(data.get('content', '')) > 50000:
            raise serializers.ValidationError('Текст слишком длинный')
        return data


class LessonDraftSerializer(serializers.Serializer):
    revision = serializers.IntegerField(required=False, min_value=0)
    title = serializers.CharField(max_length=200)
    description = serializers.CharField(allow_blank=True, required=False)
    blocks = BlockSerializer(many=True)
    attachments = serializers.ListField(child=serializers.IntegerField(), required=False)
