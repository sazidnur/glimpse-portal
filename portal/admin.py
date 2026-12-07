from django.contrib import admin
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group, User
from django import forms
from django.urls import path, reverse
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone as django_timezone
from django.utils.html import format_html, format_html_join
from django.template.response import TemplateResponse
from django.conf import settings
from django.db.models import Q
from django.templatetags.static import static
from unfold.admin import ModelAdmin
from unfold.decorators import action, display
from unfold.widgets import UnfoldAdminCheckboxSelectMultipleWidget, UnfoldAdminTextareaWidget
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm
from rest_framework.authtoken.admin import TokenAdmin as DRFTokenAdmin
from rest_framework.authtoken.models import TokenProxy

from api.v1.resources import news_cache, video_cache, metadata_cache, rebuild_metadata_cache
from .models import (
    IMAGE_FILES,
    Categories,
    Divisions,
    Extradetails,
    OpenAIJob,
    OpenAIJobLog,
    LiveFeedPublishedItem,
    News,
    NewsVideo,
    PushDevice,
    PushDigestSlot,
    PushNotification,
    SearchReindexJob,
    SocialPost,
    SocialRender,
    Sourcealias,
    Timelines,
    Topics,
    VideoSeries,
    Videopublishers,
    Videos,
)
from .openai.jobs import cancel_openai_job
from . import posthog
from .push import service as push_service
from .push.digest import BANGLADESH
from .search import reindex
from .tasks import video_continue, video_publish_due
from .video import pipeline as video_pipeline, social as video_social
from .video.pipeline import source_name as video_source_name
from .youtube import validate_youtube_shorts_url

import json
import urllib.request
from urllib.parse import urlencode
import urllib.error
from datetime import datetime, timedelta, timezone
import logging


logger = logging.getLogger(__name__)


CACHE_REGISTRY = [
    {"key": "news", "label": "News", "cache": news_cache},
    {"key": "video", "label": "Videos", "cache": video_cache},
]


def _cache_by_key(key):
    for entry in CACHE_REGISTRY:
        if entry["key"] == key:
            return entry
    return None



def cache_dashboard_view(request):
    resources_json = json.dumps([{"key": e["key"], "label": e["label"]} for e in CACHE_REGISTRY])
    context = {
        **admin.site.each_context(request),
        'title': 'Redis Cache Dashboard',
        'resources_json': resources_json,
    }
    return TemplateResponse(request, 'admin/cache_dashboard.html', context)


def cache_stats_json(request, key):
    entry = _cache_by_key(key)
    if not entry:
        return JsonResponse({'error': 'Unknown cache key'}, status=404)
    try:
        stats = entry["cache"].stats()
        stats['db_total'] = entry["cache"].queryset().count()
        return JsonResponse(stats)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def cache_warm_json(request, key):
    entry = _cache_by_key(key)
    if not entry:
        return JsonResponse({'error': 'Unknown cache key'}, status=404)
    try:
        count = entry["cache"].warm()
        return JsonResponse({'warmed': count})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def cache_flush_json(request, key):
    entry = _cache_by_key(key)
    if not entry:
        return JsonResponse({'error': 'Unknown cache key'}, status=404)
    try:
        entry["cache"].flush()
        return JsonResponse({'flushed': True})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def metadata_flush_json(request):
    """Flush the metadata Redis cache. Next API request rebuilds it from DB."""
    try:
        metadata_cache.flush()
        return JsonResponse({'flushed': True, 'message': 'Metadata cache purged. Next request will rebuild from DB.'})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def metadata_stats_json(request):
    try:
        stats = metadata_cache.stats()
        db_counts = {
            "categories": Categories.objects.count(),
            "topics": Topics.objects.count(),
            "divisions": Divisions.objects.count(),
            "publishers": Videopublishers.objects.count(),
            "source_aliases": Sourcealias.objects.count(),
        }
        stats["db_counts"] = db_counts
        stats["db_total"] = sum(db_counts.values())
        return JsonResponse(stats)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def metadata_rebuild_json(request):
    """Flush metadata cache then immediately rebuild it from DB."""
    try:
        metadata_cache.flush()
        rebuild_metadata_cache()
        return JsonResponse({'rebuilt': True, 'message': 'Metadata cache purged and rebuilt from DB.'})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def content_stats_json(request):
    """Return content stats as JSON for AJAX time filter updates."""
    from datetime import datetime, timedelta, timezone as tz
    
    period = request.GET.get('period', 'all')
    days_map = {
        'today': 1,
        '7d': 7,
        '30d': 30,
        '365d': 365,
        'all': None,
    }
    days = days_map.get(period)
    
    news_qs = News.objects.all()
    videos_qs = Videos.objects.all()
    
    if days:
        cutoff = datetime.now(tz.utc) - timedelta(days=days)
        news_qs = news_qs.filter(timestamp__gte=cutoff)
        videos_qs = videos_qs.filter(timestamp__gte=cutoff)
    
    return JsonResponse({
        'news': news_qs.count(),
        'videos': videos_qs.count(),
        'categories': Categories.objects.filter(live_feed_type=0).count(),
        'categories_active': Categories.objects.filter(enabled=True, live_feed_type=0).count(),
        'live_feed': Categories.objects.filter(live_feed_type__gt=0).count(),
        'live_feed_active': Categories.objects.filter(enabled=True, live_feed_type__gt=0).count(),
        'topics': Topics.objects.count(),
    })


class VideosAdmin(ModelAdmin):
    class VideoAdminForm(forms.ModelForm):
        class Meta:
            model = Videos
            fields = '__all__'

        def clean_videourl(self):
            url = (self.cleaned_data.get('videourl') or '').strip()
            if not url:
                return url
            validate_youtube_shorts_url(url)
            return url

    form = VideoAdminForm

    list_display = ['id', 'title', 'publisher_name', 'timestamp', 'score', 'thumbnail_preview_small']
    list_per_page = 25
    list_select_related = ['publisher']
    ordering = ['-id']
    show_full_result_count = False
    search_fields = ['title', 'source']
    list_filter = ['publisher', 'timestamp']
    list_filter_submit = True
    readonly_fields = [
        'id', 'title', 'videourl', 'source', 'publisher',
        'timestamp', 'score', 'thumbnailurl',
        'thumbnail_preview',
    ]
    fieldsets = (
        ('Add Video', {
            'fields': ('youtube_url_input',),
            'description': 'Paste a YouTube Shorts URL to auto-fetch video details.',
        }),
        ('Video Details', {
            'fields': ('title', 'videourl', 'source', 'publisher', 'timestamp', 'score'),
        }),
        ('Thumbnail', {
            'fields': ('thumbnailurl', 'thumbnail_preview'),
        }),
    )

    class Media:
        css = {
            'all': ('admin/css/forms.css', 'admin/css/videos.css')
        }
        js = ('admin/js/videos.js',)

    def get_readonly_fields(self, request, obj=None):
        if obj:
            return self.readonly_fields
        return ['id', 'youtube_url_input', 'thumbnail_preview']

    def get_fieldsets(self, request, obj=None):
        if obj:
            return (
                ('Video Details', {
                    'fields': ('title', 'videourl', 'source', 'publisher', 'timestamp', 'score'),
                }),
                ('Thumbnail', {
                    'fields': ('thumbnailurl', 'thumbnail_preview'),
                }),
            )
        return self.fieldsets

    def publisher_name(self, obj):
        if obj.publisher:
            return obj.publisher.title
        return '-'
    publisher_name.short_description = 'Publisher'

    def thumbnail_preview_small(self, obj):
        if obj.thumbnailurl:
            return format_html(
                '<img src="{}" class="h-10 rounded object-cover" />',
                obj.thumbnailurl,
            )
        return '-'
    thumbnail_preview_small.short_description = 'Thumb'

    def thumbnail_preview(self, obj):
        if obj.thumbnailurl:
            return format_html(
                '<img src="{}" class="max-w-md rounded-lg shadow-lg" />',
                obj.thumbnailurl,
            )
        return '-'
    thumbnail_preview.short_description = 'Preview'

    def youtube_url_input(self, obj):
        return format_html(
            '''<div class="flex flex-col gap-3">
                <div class="flex flex-col sm:flex-row gap-3">
                    <input type="text" id="youtube-url-input" 
                        placeholder="https://www.youtube.com/shorts/abc123def45"
                        class="flex-1 px-4 py-2.5 text-sm border border-base-300 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-primary-500 dark:bg-base-800 dark:border-base-700 dark:text-white" />
                    <button type="button" id="fetch-youtube-btn" 
                        class="px-6 py-2.5 text-sm font-medium bg-primary-600 text-white rounded-lg hover:bg-primary-700 transition-colors cursor-pointer">
                        Fetch &amp; Save
                    </button>
                </div>
                <div id="youtube-fetch-status"></div>
            </div>'''
        )
    youtube_url_input.short_description = 'YouTube URL'

    def has_add_permission(self, request):
        return True

    def has_change_permission(self, request, obj=None):
        return True

class VideopublishersAdmin(ModelAdmin):
    list_display = ['id', 'title', 'url', 'platform', 'icon_preview']
    list_per_page = 25
    search_fields = ['title', 'url']
    change_list_template = 'admin/portal/videopublishers/change_list.html'

    def icon_preview(self, obj):
        if obj.profileiconurl:
            return format_html(
                '<img src="{}" style="height:24px;border-radius:50%;" />',
                obj.profileiconurl,
            )
        return '-'
    icon_preview.short_description = 'Icon'

    def get_urls(self):
        custom_urls = [
            path('fetch-missing-icons/', self.admin_site.admin_view(self.fetch_missing_icons), name='fetch_missing_icons'),
            path('refresh-all-icons/', self.admin_site.admin_view(self.refresh_all_icons), name='refresh_all_icons'),
        ]
        return custom_urls + super().get_urls()

    def _update_icons(self, queryset):
        from .youtube import fetch_channel_icon

        updated = 0
        attempted = 0
        no_icon = 0
        failed = 0

        for publisher in queryset.iterator():
            attempted += 1
            try:
                icon_url = fetch_channel_icon(publisher.url)
                if icon_url:
                    if publisher.profileiconurl != icon_url:
                        publisher.profileiconurl = icon_url
                        publisher.save(update_fields=['profileiconurl'])
                        updated += 1
                else:
                    no_icon += 1
            except Exception:
                failed += 1
                logger.exception(
                    'Publisher icon refresh failed for id=%s url=%s',
                    publisher.id,
                    publisher.url,
                )

        logger.info(
            'Publisher icon refresh summary: attempted=%s updated=%s no_icon=%s failed=%s',
            attempted,
            updated,
            no_icon,
            failed,
        )
        return {
            'attempted': attempted,
            'updated': updated,
            'no_icon': no_icon,
            'failed': failed,
        }

    def fetch_missing_icons(self, request):
        missing = Videopublishers.objects.filter(
            Q(profileiconurl__isnull=True) | Q(profileiconurl='')
        )
        stats = self._update_icons(missing)
        return JsonResponse(stats)

    def refresh_all_icons(self, request):
        stats = self._update_icons(Videopublishers.objects.all())
        return JsonResponse(stats)


admin.site.register(Videos, VideosAdmin)
admin.site.register(Videopublishers, VideopublishersAdmin)


class NewsAdmin(ModelAdmin):
    class NewsAdminForm(forms.ModelForm):
        imageurl = forms.CharField(
            label='Image URL',
            required=False,
            widget=forms.URLInput,
            help_text='URL of the image shown with this news story.',
        )

        class Meta:
            model = News
            fields = '__all__'
            labels = {
                'categoryid': 'Category',
                'divisionid': 'Division',
                'topic': 'Topic',
            }

    form = NewsAdminForm
    list_display = ['id', 'title', 'source', 'timestamp', 'score']
    actions_row = ['compose_push']
    list_per_page = 25
    search_fields = ['title', 'source', 'summary']
    list_filter = ['timestamp']
    list_filter_submit = True
    ordering = ['-timestamp']
    readonly_fields = ['id']
    fieldsets = (
        (None, {
            'fields': ('title', 'source', 'summary'),
        }),
        ('Image', {
            'fields': ('imageurl',),
        }),
        ('Classification', {
            'fields': ('categoryid', 'topic', 'divisionid'),
        }),
        ('Metadata', {
            'fields': ('timestamp', 'score'),
            'classes': ('collapse',),
        }),
    )

    @action(description='Push', icon='notifications_active', url_path='compose-push')
    def compose_push(self, request, object_id):
        url = reverse('admin:data_pushnotification_add')
        return redirect(f'{url}?source={PushNotification.Source.NEWS}&news={object_id}')


admin.site.register(News, NewsAdmin)


PUSH_COMPOSE_FIELDS = ('target', 'source', 'news', 'title', 'body', 'image_url', 'scheduled_at')
PUSH_REPORT_FIELDS = (
    'status', 'origin', 'created_by', 'created_at', 'started_at', 'finished_at',
    'fcm_message_id', 'fcm_error', 'ios_sent', 'ios_failed', 'ios_invalidated', 'ios_error',
)
PUSH_STATUS_COLORS = {
    PushNotification.Status.SCHEDULED: 'info',
    PushNotification.Status.QUEUED: 'info',
    PushNotification.Status.SENDING: 'warning',
    PushNotification.Status.SENT: 'success',
    PushNotification.Status.PARTIAL: 'warning',
    PushNotification.Status.FAILED: 'danger',
}


class PushNotificationForm(forms.ModelForm):
    class Meta:
        model = PushNotification
        fields = PUSH_COMPOSE_FIELDS
        widgets = {'body': UnfoldAdminTextareaWidget(attrs={'rows': 3})}
        help_texts = {'scheduled_at': f'Leave empty to send immediately. Time zone: {settings.TIME_ZONE}.'}

    def clean(self):
        released = PushNotification.objects.filter(pk=self.instance.pk).exclude(status=PushNotification.Status.SCHEDULED)
        if self.instance.pk and released.exists():
            raise forms.ValidationError('This notification has already been released and can no longer be edited.')
        return super().clean()


@admin.register(PushNotification)
class PushNotificationAdmin(ModelAdmin):
    form = PushNotificationForm
    list_display = ['title', 'display_target', 'display_status', 'display_when', 'display_delivery', 'origin']
    list_filter = ['status', 'target', 'source', 'origin']
    list_filter_submit = True
    search_fields = ['title', 'body']
    ordering = ['-created_at']
    autocomplete_fields = ['news']
    radio_fields = {'target': admin.HORIZONTAL, 'source': admin.HORIZONTAL}
    conditional_fields = {'news': "source == 'news'"}
    actions = ['cancel_selected']
    actions_detail = ['send_now_detail', 'cancel_detail']

    class Media:
        js = ('admin/js/push_notification.js',)

    def get_fieldsets(self, request, obj=None):
        fieldsets = [
            ('Audience', {'fields': ('target',)}),
            ('Content', {'fields': ('source', 'news', 'title', 'body', 'image_url')}),
            ('Delivery', {'fields': ('scheduled_at',)}),
        ]
        if obj:
            fieldsets.append(('Report', {'fields': PUSH_REPORT_FIELDS}))
        return fieldsets

    def get_readonly_fields(self, request, obj=None):
        return PUSH_REPORT_FIELDS if obj else ()

    def has_change_permission(self, request, obj=None):
        allowed = super().has_change_permission(request, obj)
        return allowed and (obj is None or obj.status == PushNotification.Status.SCHEDULED)

    def has_send_push_permission(self, request, obj=None):
        return request.user.has_perm('data.change_pushnotification')

    def get_urls(self):
        return [
            path(
                'news-preview/<int:news_id>/',
                self.admin_site.admin_view(self.news_preview),
                name='data_pushnotification_news_preview',
            ),
        ] + super().get_urls()

    def news_preview(self, request, news_id):
        candidate = PushNotification(source=PushNotification.Source.NEWS, news=get_object_or_404(News, pk=news_id))
        candidate._fill_from_news()
        return JsonResponse({'title': candidate.title, 'body': candidate.body, 'image_url': candidate.image_url})

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
            obj.origin = PushNotification.Origin.PORTAL
        push_service.submit(obj)
        if obj.status == PushNotification.Status.SCHEDULED:
            self.message_user(request, f'Scheduled for {obj.scheduled_at:%Y-%m-%d %H:%M} {settings.TIME_ZONE}.')
        else:
            self.message_user(request, f'Sending to {obj.get_target_display()}.')

    @display(description='Target', label={'all': 'primary', 'android': 'success', 'ios': 'info'})
    def display_target(self, obj):
        return obj.target, obj.get_target_display()

    @display(description='Status', label=PUSH_STATUS_COLORS)
    def display_status(self, obj):
        return obj.status, obj.get_status_display()

    @display(description='When', ordering='scheduled_at')
    def display_when(self, obj):
        return obj.finished_at or obj.scheduled_at or obj.created_at

    @display(description='Delivery')
    def display_delivery(self, obj):
        if not obj.finished_at or obj.status == PushNotification.Status.CANCELLED:
            return '—'
        parts = []
        if obj.includes_android:
            parts.append('Android ✓' if obj.fcm_message_id else 'Android ✗')
        if obj.includes_ios:
            parts.append(f'iOS {obj.ios_sent}/{obj.ios_sent + obj.ios_failed}')
        return ' · '.join(parts)

    @admin.action(description='Cancel selected scheduled notifications', permissions=['send_push'])
    def cancel_selected(self, request, queryset):
        cancelled = sum(push_service.cancel(notification) for notification in queryset)
        self.message_user(request, f'Cancelled {cancelled} notification(s).')

    @action(description='Send now', icon='send', permissions=['send_push'])
    def send_now_detail(self, request, object_id):
        notification = get_object_or_404(PushNotification, pk=object_id)
        if push_service.send_now(notification):
            self.message_user(request, 'Sending now.')
        else:
            self.message_user(request, 'Only scheduled notifications can be sent early.', level='warning')
        return redirect(reverse('admin:data_pushnotification_change', args=[object_id]))

    @action(description='Cancel', icon='cancel', permissions=['send_push'])
    def cancel_detail(self, request, object_id):
        notification = get_object_or_404(PushNotification, pk=object_id)
        if push_service.cancel(notification):
            self.message_user(request, 'Notification cancelled.')
        else:
            status = notification.get_status_display().lower()
            self.message_user(request, f'A {status} notification cannot be cancelled.', level='warning')
        return redirect(reverse('admin:data_pushnotification_change', args=[object_id]))


@admin.register(PushDigestSlot)
class PushDigestSlotAdmin(ModelAdmin):
    list_display = ['send_time', 'pushes', 'gap_minutes', 'enabled', 'display_sends']
    list_display_links = ['send_time']
    list_editable = ['pushes', 'gap_minutes', 'enabled']

    @display(description='Sends at (Bangladesh)')
    def display_sends(self, obj):
        start = datetime.combine(datetime.min, obj.send_time)
        return ', '.join(f'{start + timedelta(minutes=obj.gap_minutes * i):%H:%M}' for i in range(obj.pushes))


@admin.register(PushDevice)
class PushDeviceAdmin(ModelAdmin):
    list_display = [
        'display_token', 'display_platform', 'environment', 'enabled',
        'locale', 'app_version', 'display_health', 'updated_at',
    ]
    list_filter = ['platform', 'environment', 'enabled', 'locale', ('invalidated_at', admin.EmptyFieldListFilter)]
    list_filter_submit = True
    search_fields = ['token', 'app_version']
    ordering = ['-updated_at']
    readonly_fields = [field.name for field in PushDevice._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @display(description='Token')
    def display_token(self, obj):
        return f'{obj.token[:16]}…'

    @display(description='Platform', label={'android': 'success', 'ios': 'info'})
    def display_platform(self, obj):
        return obj.platform, obj.get_platform_display()

    @display(description='Health', label={'active': 'success', 'error': 'warning', 'invalid': 'danger'})
    def display_health(self, obj):
        if obj.invalidated_at:
            return 'invalid', obj.last_error or 'Invalid'
        if obj.last_error:
            return 'error', obj.last_error
        return 'active', 'Active'


class PrettyJSONWidget(forms.Textarea):
    """A textarea widget that formats JSON nicely with code editor styling."""

    def __init__(self, attrs=None):
        default_attrs = {
            'rows': 12,
            'spellcheck': 'false',
            'class': 'vLargeTextField',
            'style': (
                'font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace; '
                'font-size: 13px; '
                'line-height: 1.6; '
                'tab-size: 2; '
                'width: 100%; '
                'resize: vertical; '
            ),
        }
        if attrs:
            default_attrs.update(attrs)
        super().__init__(attrs=default_attrs)

    def format_value(self, value):
        if value is None:
            return '{}'
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                return value
        try:
            return json.dumps(value, indent=2, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Categories
        fields = '__all__'
        widgets = {
            'config': PrettyJSONWidget(),
        }


class CategoriesAdmin(ModelAdmin):
    form = CategoryForm
    list_display = ['id', 'name', 'enabled', 'order', 'live_feed_type', 'separate_feed', 'live_feed_badge', 'has_config']
    list_editable = ['enabled', 'order', 'live_feed_type', 'separate_feed']
    list_per_page = 50
    search_fields = ['name']
    list_filter = ['enabled', 'live_feed_type']
    list_filter_submit = True
    ordering = ['order', 'id']

    def get_fieldsets(self, request, obj=None):
        return (
            (None, {'fields': ('name', 'enabled', 'order', 'live_feed_type', 'separate_feed')}),
            ('Configuration', {
                'fields': ('config',),
                'description': 'JSON configuration. For live feed categories: "initial_fanout_limit" (default: 50), "initial_fanout_data" (dict).',
            }),
        )

    def live_feed_badge(self, obj):
        lft = getattr(obj, 'live_feed_type', 0) or 0
        if lft > 0:
            return format_html(
                '<span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-green-100 text-green-800 dark:bg-green-900/30 dark:text-green-400">LIVE {}</span>',
                lft
            )
        return '-'
    live_feed_badge.short_description = 'Live'

    def has_config(self, obj):
        config = getattr(obj, 'config', None)
        if config and isinstance(config, dict) and len(config) > 0:
            return format_html(
                '<span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-blue-100 text-blue-800 dark:bg-blue-900/30 dark:text-blue-400">Yes</span>'
            )
        return '-'
    has_config.short_description = 'Config'


admin.site.register(Categories, CategoriesAdmin)


class LiveFeedPublishedItemAdmin(ModelAdmin):
    list_display = ['id', 'category', 'title_preview', 'impact_badge', 'hub', 'timestamp', 'created_at']
    list_per_page = 100
    search_fields = ['title']
    list_filter = ['category', 'hub', 'impact']
    list_filter_submit = True
    ordering = ['-created_at']
    date_hierarchy = 'created_at'
    readonly_fields = ['id', 'category', 'sequence_id', 'title', 'impact', 'timestamp', 'hub', 'payload', 'created_at']

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('category').filter(category__live_feed_type__gt=0)

    def title_preview(self, obj):
        title = obj.title or ''
        if len(title) > 60:
            return title[:60] + '...'
        return title
    title_preview.short_description = 'Title'

    def impact_badge(self, obj):
        impact = obj.impact or 0
        if impact == 2:
            return format_html(
                '<span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-red-100 text-red-800 dark:bg-red-900/30 dark:text-red-400">High</span>'
            )
        elif impact == 1:
            return format_html(
                '<span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-yellow-100 text-yellow-800 dark:bg-yellow-900/30 dark:text-yellow-400">Medium</span>'
            )
        return format_html(
            '<span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-base-100 text-base-600 dark:bg-base-800 dark:text-base-400">Low</span>'
        )
    impact_badge.short_description = 'Impact'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


admin.site.register(LiveFeedPublishedItem, LiveFeedPublishedItemAdmin)


class OpenAIJobLogInline(admin.TabularInline):
    model = OpenAIJobLog
    extra = 0
    can_delete = False
    ordering = ['-created_at']
    readonly_fields = ['created_at', 'level', 'message', 'details']
    fields = ['created_at', 'level', 'message', 'details']

    def has_add_permission(self, request, obj=None):
        return False


class OpenAIJobAdmin(ModelAdmin):
    list_display = [
        'id',
        'status',
        'mode',
        'source',
        'source_item_id',
        'provider_batch_id',
        'category_id',
        'impact',
        'created_at',
        'updated_at',
    ]
    list_filter = ['status', 'mode', 'source', 'target_lang', 'created_at']
    list_filter_submit = True
    search_fields = ['source_item_id', 'original_title', 'translated_title', 'provider_batch_id', 'provider_response_id']
    readonly_fields = [
        'id',
        'pipeline',
        'source',
        'source_item_id',
        'target_lang',
        'target_hub',
        'category_id',
        'impact',
        'timestamp',
        'mode',
        'status',
        'cancel_requested',
        'cancelled_at',
        'system_prompt',
        'user_payload',
        'response_schema',
        'original_title',
        'translated_title',
        'provider_batch_id',
        'provider_response_id',
        'celery_task_id',
        'batch_deadline_at',
        'provider_request',
        'provider_response',
        'publish_result',
        'error_message',
        'published_at',
        'created_at',
        'updated_at',
    ]
    actions = ['cancel_selected_jobs']
    inlines = [OpenAIJobLogInline]
    ordering = ['-created_at']

    fieldsets = (
        ('Identity', {
            'fields': ('id', 'pipeline', 'source', 'source_item_id', 'target_lang', 'mode', 'status'),
        }),
        ('Publish Target', {
            'fields': ('target_hub', 'category_id', 'impact', 'timestamp', 'published_at'),
        }),
        ('Request', {
            'fields': ('system_prompt', 'user_payload', 'response_schema', 'original_title'),
        }),
        ('Result', {
            'fields': ('translated_title', 'provider_response_id', 'provider_batch_id', 'batch_deadline_at'),
        }),
        ('Diagnostics', {
            'fields': (
                'cancel_requested',
                'cancelled_at',
                'celery_task_id',
                'provider_request',
                'provider_response',
                'publish_result',
                'error_message',
                'created_at',
                'updated_at',
            ),
        }),
    )

    def has_add_permission(self, request):
        return False

    def cancel_selected_jobs(self, request, queryset):
        count = 0
        for job in queryset.iterator():
            if job.is_terminal:
                continue
            cancel_openai_job(job, reason=f'manual cancel by admin user={request.user}')
            count += 1
        self.message_user(request, f'Cancellation requested for {count} job(s).')

    cancel_selected_jobs.short_description = 'Cancel selected OpenAI jobs'


class OpenAIJobLogAdmin(ModelAdmin):
    list_display = ['id', 'job', 'level', 'message', 'created_at']
    list_filter = ['level', 'created_at']
    list_filter_submit = True
    search_fields = ['message', 'job__source_item_id', 'job__source']
    readonly_fields = ['id', 'job', 'level', 'message', 'details', 'created_at']
    ordering = ['-created_at']

    def has_add_permission(self, request):
        return False


admin.site.register(OpenAIJob, OpenAIJobAdmin)
admin.site.register(OpenAIJobLog, OpenAIJobLogAdmin)


REINDEX_STATUS_COLORS = {
    SearchReindexJob.Status.QUEUED: 'info',
    SearchReindexJob.Status.RUNNING: 'warning',
    SearchReindexJob.Status.CANCELLING: 'warning',
    SearchReindexJob.Status.SUCCEEDED: 'success',
    SearchReindexJob.Status.FAILED: 'danger',
}


class VideoSeriesForm(forms.ModelForm):
    weekdays = forms.TypedMultipleChoiceField(
        choices=VideoSeries.WEEKDAYS, coerce=int, required=False,
        widget=UnfoldAdminCheckboxSelectMultipleWidget, help_text='None ticked: every day.')

    class Meta:
        model = VideoSeries
        fields = '__all__'
        widgets = {
            'pick_prompt': UnfoldAdminTextareaWidget(attrs={'rows': 14}),
            'script_prompt': UnfoldAdminTextareaWidget(attrs={'rows': 14}),
            'review_prompt': UnfoldAdminTextareaWidget(attrs={'rows': 10}),
            'template_props': PrettyJSONWidget(attrs={'rows': 6}),
        }


@admin.register(VideoSeries)
class VideoSeriesAdmin(ModelAdmin):
    form = VideoSeriesForm
    list_display = ['name', 'enabled', 'publish_times', 'display_days', 'story_count', 'auto_approve',
                    'ai_review', 'display_publishing', 'display_setup']
    readonly_fields = ['display_setup']
    actions_detail = ['make_now']
    fieldsets = [
        (None, {'fields': ('name', 'enabled', 'template', 'display_setup')}),
        ('Schedule', {'fields': ('publish_times', 'weekdays', 'lead_minutes')}),
        ('Stories', {'fields': ('category', 'candidate_hours', 'story_count')}),
        ('Script', {'fields': ('model', 'target_words', 'pick_prompt', 'script_prompt')}),
        ('AI editor', {'fields': ('ai_review', 'review_prompt')}),
        ('Approval and publishing', {'fields': ('auto_approve', 'publish_facebook', 'publish_youtube')}),
        ('Voice', {'fields': ('voice_id', 'voice_model', 'voice_speed')}),
        ('Branding', {'fields': ('music', 'music_volume', 'logo', 'template_props')}),
    ]

    def has_make_video_permission(self, request, obj=None):
        return request.user.has_perm('data.add_newsvideo')

    @display(description='Days')
    def display_days(self, obj):
        return ', '.join(label for day, label in VideoSeries.WEEKDAYS if day in obj.weekdays) or 'Every day'

    @display(description='Publishes to')
    def display_publishing(self, obj):
        platforms = ((obj.publish_facebook, 'Facebook'), (obj.publish_youtube, 'YouTube'))
        return ', '.join(name for on, name in platforms if on) or '—'

    @display(description='Setup')
    def display_setup(self, obj):
        if not obj.pk:
            return '—'
        missing = video_social.missing_settings(obj) + ([] if obj.voice_id else ['a voice ID'])
        return f'Missing: {", ".join(missing)}' if missing else 'Ready'

    @action(description='Make a video now', icon='movie', permissions=['make_video'])
    def make_now(self, request, object_id):
        series = get_object_or_404(VideoSeries, pk=object_id)
        video = NewsVideo.objects.create(series=series, publish_at=django_timezone.now().replace(microsecond=0),
                                         status=NewsVideo.Status.DRAFTING)
        video_continue(video)
        self.message_user(request, 'Writing the script now.')
        return redirect(reverse('admin:data_newsvideo_change', args=[video.pk]))


VIDEO_STATUS_COLORS = {
    NewsVideo.Status.DRAFTING: 'info',
    NewsVideo.Status.REVIEW: 'warning',
    NewsVideo.Status.VOICING: 'info',
    NewsVideo.Status.QUEUED: 'info',
    NewsVideo.Status.RENDERING: 'info',
    NewsVideo.Status.RENDERED: 'primary',
    NewsVideo.Status.PUBLISHING: 'info',
    NewsVideo.Status.PUBLISHED: 'success',
    NewsVideo.Status.FAILED: 'danger',
}
SCRIPT_EDITABLE = (NewsVideo.Status.REVIEW, NewsVideo.Status.FAILED, NewsVideo.Status.SKIPPED, NewsVideo.Status.CANCELLED)
TIME_LOCKED = (NewsVideo.Status.PUBLISHING, NewsVideo.Status.PUBLISHED)


class NewsVideoForm(forms.ModelForm):
    class Meta:
        model = NewsVideo
        fields = ['publish_at', 'script']
        widgets = {'script': PrettyJSONWidget(attrs={'rows': 24})}
        labels = {'publish_at': 'Publish (Bangladesh)'}
        help_texts = {'publish_at': 'A time already passed publishes the ready video within a minute.'}

    def clean_script(self):
        script = self.cleaned_data['script']
        news_ids = set(self.instance.news.values_list('id', flat=True))
        scenes = script.get('scenes') if isinstance(script, dict) else None
        if not (isinstance(script, dict) and isinstance(script.get('title'), str)
                and isinstance(script.get('description'), str) and isinstance(scenes, list) and scenes):
            raise forms.ValidationError('The script needs "title", "description" and a non-empty "scenes" list.')
        for number, scene in enumerate(scenes, 1):
            if not (isinstance(scene, dict) and str(scene.get('narration', '')).strip()
                    and isinstance(scene.get('caption'), str) and isinstance(scene.get('news_ids'), list)):
                raise forms.ValidationError(f'Scene {number} needs "narration", "caption" and "news_ids".')
            if not set(scene['news_ids']) <= news_ids:
                raise forms.ValidationError(f'Scene {number} uses news not in this video. Use: {sorted(news_ids)}.')
        return script


@admin.register(NewsVideo)
class NewsVideoAdmin(ModelAdmin):
    form = NewsVideoForm
    list_display = ['display_title', 'series', 'display_publish_at', 'display_status', 'display_issues']
    list_filter = ['status', 'series']
    list_filter_submit = True
    ordering = ['-publish_at']
    actions_detail = ['approve', 'retry', 'render_again', 'publish_now', 'cancel']
    fieldsets = [
        ('Video', {'fields': ('display_preview', 'series', 'publish_at', 'display_status', 'error')}),
        ('Script', {'fields': ('display_issues_detail', 'script', 'display_stories')}),
        ('Published', {'fields': ('display_links', 'published_at', 'approved_by')}),
    ]

    def get_readonly_fields(self, request, obj=None):
        fields = ['display_preview', 'series', 'display_status', 'error',
                  'display_issues_detail', 'display_stories', 'display_links', 'published_at', 'approved_by']
        if not (obj and obj.status in SCRIPT_EDITABLE):
            fields.append('script')
        if not obj or obj.status in TIME_LOCKED:
            fields.append('publish_at')
        return fields

    def changeform_view(self, *args, **kwargs):
        # Editors read and enter times in Bangladesh time; rendered here, as the override ends with this call.
        with django_timezone.override(BANGLADESH):
            response = super().changeform_view(*args, **kwargs)
            return response.render() if hasattr(response, 'render') else response

    def has_add_permission(self, request):
        return False

    def has_video_permission(self, request, obj=None):
        return request.user.has_perm('data.change_newsvideo')

    def save_model(self, request, obj, form, change):
        if 'script' in form.changed_data:
            for field in (obj.audio, obj.video, obj.thumbnail):
                if field:
                    field.delete(save=False)
            obj.timings = {}
        super().save_model(request, obj, form, change)

    @display(description='Title')
    def display_title(self, obj):
        return obj.script.get('title') or str(obj.series)

    @display(description='Publish (Bangladesh)', ordering='publish_at')
    def display_publish_at(self, obj):
        return f'{obj.publish_at.astimezone(BANGLADESH):%Y-%m-%d %H:%M}'

    @display(description='Status', label=VIDEO_STATUS_COLORS)
    def display_status(self, obj):
        return obj.status, obj.get_status_display()

    @display(description='AI review')
    def display_issues(self, obj):
        open_issues = sum(not issue.get('fixed') for issue in obj.issues)
        return f'{open_issues} to check, {len(obj.issues) - open_issues} fixed' if obj.issues else '—'

    @display(description='AI review')
    def display_issues_detail(self, obj):
        if not obj.issues:
            return 'No issues found.' if obj.script else '—'
        return format_html('<ul class="list-disc pl-5">{}</ul>', format_html_join(
            '', '<li>Scene {}: {} <em>({})</em></li>', ((issue['scene'], issue['problem'],
                                                         'fixed' if issue.get('fixed') else 'needs you')
                                                        for issue in obj.issues)))

    @display(description='Preview')
    def display_preview(self, obj):
        if not obj.video:
            return '—'
        return format_html(
            '<video src="{}" poster="{}" controls preload="metadata" '
            'style="max-height:640px;aspect-ratio:9/16;border-radius:8px"></video>'
            '<a href="{}" download class="block mt-2 underline">Download MP4</a>',
            obj.video.url, obj.thumbnail.url if obj.thumbnail else '', obj.video.url)

    @display(description='Stories')
    def display_stories(self, obj):
        aliases = list(Sourcealias.objects.all())
        return format_html('<ul class="list-disc pl-5">{}</ul>', format_html_join(
            '', '<li>#{} <a href="{}" target="_blank" class="underline">{}</a> · {}</li>',
            ((news.id, news.source, news.title, video_source_name(news.source, aliases)) for news in obj.news.all()),
        )) if obj.pk and obj.news.exists() else '—'

    @display(description='Links')
    def display_links(self, obj):
        links = []
        if obj.facebook_id:
            links.append((f'https://www.facebook.com/reel/{obj.facebook_id}', 'Facebook'))
        if obj.youtube_id:
            links.append((f'https://www.youtube.com/shorts/{obj.youtube_id}', 'YouTube'))
        return format_html_join(' · ', '<a href="{}" target="_blank" class="underline">{}</a>', links) if links else '—'

    @action(description='Approve', icon='check', permissions=['video'])
    def approve(self, request, object_id):
        video = get_object_or_404(NewsVideo, pk=object_id)
        if video_pipeline.approve(video, request.user):
            video_continue(video)
            self.message_user(request, 'Approved. Recording the voice, then it goes to the renderer.')
        else:
            self.message_user(request, 'Only videos that need review can be approved.', level='warning')
        return redirect(reverse('admin:data_newsvideo_change', args=[object_id]))

    @action(description='Retry', icon='replay', permissions=['video'])
    def retry(self, request, object_id):
        video = get_object_or_404(NewsVideo, pk=object_id)
        if video_pipeline.retry(video):
            video_continue(video)
            self.message_user(request, f'Continuing: {video.get_status_display().lower()}.')
        else:
            self.message_user(request, 'Only failed, skipped or cancelled videos can be retried.', level='warning')
        return redirect(reverse('admin:data_newsvideo_change', args=[object_id]))

    @action(description='Render again', icon='movie', permissions=['video'])
    def render_again(self, request, object_id):
        if video_pipeline.render_again(get_object_or_404(NewsVideo, pk=object_id)):
            self.message_user(request, 'Rendering again with the same script and voice. It is not posted again.')
        else:
            self.message_user(request, 'Only ready or published videos that still have their voice can be rendered '
                                       'again.', level='warning')
        return redirect(reverse('admin:data_newsvideo_change', args=[object_id]))

    @action(description='Publish now', icon='publish', permissions=['video'])
    def publish_now(self, request, object_id):
        video = get_object_or_404(NewsVideo.objects.select_related('series'), pk=object_id)
        if not (video.series.publish_facebook or video.series.publish_youtube):
            self.message_user(request, 'Turn on Facebook or YouTube publishing on the series first.', level='warning')
        # A failed video with a render failed to publish: publishing again only retries the platforms it missed.
        elif NewsVideo.objects.filter(pk=video.pk, status__in=(NewsVideo.Status.RENDERED, NewsVideo.Status.FAILED)
                                      ).exclude(video='').update(status=NewsVideo.Status.RENDERED, error='',
                                                                 publish_at=django_timezone.now()):
            # The upload runs in the worker: in the web request it would hold the only web worker.
            video_publish_due.delay()
            self.message_user(request, 'Publishing now. Refresh in a minute to see the links.')
        else:
            self.message_user(request, 'Only ready videos, or ones that failed to publish, can be published.',
                              level='warning')
        return redirect(reverse('admin:data_newsvideo_change', args=[object_id]))

    @action(description='Cancel', icon='cancel', permissions=['video'])
    def cancel(self, request, object_id):
        if video_pipeline.cancel(get_object_or_404(NewsVideo, pk=object_id)):
            self.message_user(request, 'Video cancelled.')
        else:
            self.message_user(request, 'Published videos cannot be cancelled.', level='warning')
        return redirect(reverse('admin:data_newsvideo_change', args=[object_id]))


RENDER_STATUS_COLORS = {
    SocialRender.Status.TRANSCRIBING: 'info',
    SocialRender.Status.QUEUED: 'info',
    SocialRender.Status.RENDERING: 'info',
    SocialRender.Status.READY: 'success',
    SocialRender.Status.FAILED: 'danger',
}
RENDER_FIELDS = ('template', 'source', 'chip', 'headline', 'credit', 'subtitles')


def _media_preview(file, poster=None):
    if not file:
        return '—'
    if file.name.rsplit('.', 1)[-1].lower() in IMAGE_FILES:
        media = format_html('<img src="{}" style="max-height:540px;border-radius:8px">', file.url)
    else:
        media = format_html('<video src="{}" poster="{}" controls preload="metadata" '
                            'style="max-height:640px;border-radius:8px"></video>', file.url, poster.url if poster else '')
    return format_html('{}<a href="{}" download class="underline block mt-2">Download</a>', media, file.url)


@admin.register(SocialRender)
class SocialRenderAdmin(ModelAdmin):
    list_display = ['display_headline', 'template', 'display_status', 'created_at']
    list_filter = ['status', 'template']
    list_filter_submit = True
    actions_detail = ['make_post', 'render_again']
    fieldsets = [
        (None, {'fields': ('template', 'display_sample') + RENDER_FIELDS[1:], 'description':
            'Make a reel or a square news card from a template. Saving renders it; nothing is posted. When it is ready, '
            'preview or download it here, or click Post to post it. The result is deleted after 14 days; Render again '
            'makes it again.'}),
        ('Result', {'fields': ('display_preview', 'display_status', 'error', 'created_by')}),
    ]
    readonly_fields = ['display_sample', 'display_preview', 'display_status', 'error', 'created_by']

    def get_readonly_fields(self, request, obj=None):
        busy = obj and obj.status not in (SocialRender.Status.READY, SocialRender.Status.FAILED)
        return self.readonly_fields + (list(RENDER_FIELDS) if busy else [])

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        if 'source' in form.changed_data:
            obj.words = []
        super().save_model(request, obj, form, change)
        if not change or set(RENDER_FIELDS) & set(form.changed_data):
            video_social.make(obj)
            self.message_user(request, 'Rendering. Refresh in a few minutes to preview and download it.')
        if obj.subtitles and not str(getattr(settings, 'ELEVENLABS_API_KEY', '') or '').strip():
            self.message_user(request, 'ELEVENLABS_API_KEY is not set, so subtitles fail.', level='warning')

    @display(description='Headline')
    def display_headline(self, obj):
        return str(obj)

    @display(description='Status', label=RENDER_STATUS_COLORS)
    def display_status(self, obj):
        return obj.status, obj.get_status_display()

    @display(description='Preview')
    def display_preview(self, obj):
        return _media_preview(obj.file, obj.thumbnail)

    @display(description='Looks like')
    def display_sample(self, obj):
        # A sample of each template, made with stand-in media; it follows the template picked above.
        base = static('portal/social-templates/')
        return format_html(
            '<img id="template-sample" src="{}{}.jpg" alt="Sample of the chosen template" '
            'style="max-height:360px;border-radius:8px">'
            '<script>document.getElementById("id_template")?.addEventListener("change", (e) => '
            'document.getElementById("template-sample").src = "{}" + e.target.value + ".jpg")</script>',
            base, obj.template if obj else SocialRender.Template.REEL_PAPER, base)

    @action(description='Post', icon='send')
    def make_post(self, request, object_id):
        render = SocialRender.objects.get(pk=object_id)
        if render.status != SocialRender.Status.READY:
            self.message_user(request, 'It can be posted once it is ready.', level='warning')
            return redirect(reverse('admin:data_socialrender_change', args=[object_id]))
        prefill = {'render': render.pk, 'caption': render.headline,
                   'facebook_format': SocialPost.Format.PHOTO if render.is_card else SocialPost.Format.REEL}
        return redirect(f"{reverse('admin:data_socialpost_add')}?{urlencode(prefill)}")

    @action(description='Render again', icon='replay')
    def render_again(self, request, object_id):
        # Also remakes one whose result was deleted after 14 days: the clip or photo and the subtitles are kept.
        render = SocialRender.objects.filter(
            pk=object_id, status__in=(SocialRender.Status.READY, SocialRender.Status.FAILED)).first()
        if render:
            video_social.make(render)
            self.message_user(request, 'Rendering again. Refresh in a few minutes.')
        else:
            self.message_user(request, 'It is still being made.', level='warning')
        return redirect(reverse('admin:data_socialrender_change', args=[object_id]))


POST_STATUS_COLORS = {
    SocialPost.Status.SCHEDULED: 'info',
    SocialPost.Status.PUBLISHING: 'info',
    SocialPost.Status.PUBLISHED: 'success',
    SocialPost.Status.FAILED: 'danger',
}
POST_FIELDS = ('render', 'video', 'thumbnail', 'caption', 'facebook_format', 'publish_at')


@admin.register(SocialPost)
class SocialPostAdmin(ModelAdmin):
    list_display = ['display_caption', 'facebook_format', 'display_publish_at', 'display_status']
    list_filter = ['status', 'facebook_format']
    list_filter_submit = True
    actions_detail = ['publish_now', 'retry']
    fieldsets = [
        ('Post', {'fields': POST_FIELDS}),
        ('Status', {'fields': ('display_preview', 'display_status', 'error', 'display_link', 'published_at',
                               'created_by')}),
    ]
    readonly_fields = ['display_preview', 'display_status', 'error', 'display_link', 'published_at', 'created_by']

    def get_readonly_fields(self, request, obj=None):
        locked = obj and obj.status != SocialPost.Status.SCHEDULED
        return self.readonly_fields + (list(POST_FIELDS) if locked else [])

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'render':
            kwargs['queryset'] = SocialRender.objects.filter(status=SocialRender.Status.READY)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)
        missing = [name for name in ('FACEBOOK_PAGE_ID', 'FACEBOOK_PAGE_TOKEN')
                   if not str(getattr(settings, name, '') or '').strip()]
        if missing:
            self.message_user(request, f'Missing: {", ".join(missing)}. The post fails until they are set.',
                              level='warning')

    @display(description='Caption')
    def display_caption(self, obj):
        return str(obj)

    @display(description='Publish (Bangladesh)', ordering='publish_at')
    def display_publish_at(self, obj):
        return f'{obj.publish_at.astimezone(BANGLADESH):%Y-%m-%d %H:%M}'

    @display(description='Status', label=POST_STATUS_COLORS)
    def display_status(self, obj):
        return obj.status, obj.get_status_display()

    @display(description='Preview')
    def display_preview(self, obj):
        return _media_preview(obj.media, obj.thumbnail or (obj.render.thumbnail if obj.render else None))

    @display(description='On Facebook')
    def display_link(self, obj):
        if not obj.facebook_id:
            return '—'
        url = {SocialPost.Format.REEL: f'https://www.facebook.com/reel/{obj.facebook_id}',
               SocialPost.Format.PHOTO: f'https://www.facebook.com/photo/?fbid={obj.facebook_id}'}.get(
            obj.facebook_format, f'https://www.facebook.com/watch/?v={obj.facebook_id}')
        return format_html('<a href="{}" target="_blank" class="underline">Open</a>', url)

    @action(description='Publish now', icon='publish')
    def publish_now(self, request, object_id):
        if SocialPost.objects.filter(pk=object_id, status=SocialPost.Status.SCHEDULED).update(
                publish_at=django_timezone.now()):
            video_publish_due.delay()
            self.message_user(request, 'Posting now. Refresh in a minute to see the link.')
        else:
            self.message_user(request, 'Only scheduled posts can be posted.', level='warning')
        return redirect(reverse('admin:data_socialpost_change', args=[object_id]))

    @action(description='Retry', icon='replay')
    def retry(self, request, object_id):
        if SocialPost.objects.filter(pk=object_id, status=SocialPost.Status.FAILED).update(
                status=SocialPost.Status.SCHEDULED, publish_at=django_timezone.now(), error=''):
            video_publish_due.delay()
            self.message_user(request, 'Posting again. Refresh in a minute to see the link.')
        else:
            self.message_user(request, 'Only failed posts can be retried.', level='warning')
        return redirect(reverse('admin:data_socialpost_change', args=[object_id]))


@admin.register(SearchReindexJob)
class SearchReindexJobAdmin(ModelAdmin):
    list_display = [
        'id', 'display_status', 'trigger', 'display_progress', 'removed',
        'created_by', 'started_at', 'display_duration', 'error',
    ]
    list_filter = ['status', 'trigger']
    ordering = ['-created_at']
    actions_list = ['start_reindex']
    actions_row = ['cancel_reindex']
    list_before_template = 'admin/search/reindex_status.html'
    readonly_fields = [field.name for field in SearchReindexJob._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_reindex_permission(self, request, obj=None):
        return request.user.has_perm('data.add_searchreindexjob')

    def changelist_view(self, request, extra_context=None):
        extra_context = {**(extra_context or {}), 'active_reindex': reindex.active_job()}
        return super().changelist_view(request, extra_context)

    @action(description='Start reindex', icon='sync', permissions=['reindex'])
    def start_reindex(self, request):
        try:
            job = reindex.start(user=request.user)
        except reindex.ReindexAlreadyRunning as exc:
            self.message_user(request, f'{exc}. Wait for it to finish or cancel it first.', level='warning')
        else:
            self.message_user(request, f'Reindex #{job.id} queued.')
        return redirect(reverse('admin:data_searchreindexjob_changelist'))

    @action(description='Cancel', icon='cancel', permissions=['reindex'])
    def cancel_reindex(self, request, object_id):
        self.message_user(request, reindex.cancel(get_object_or_404(SearchReindexJob, pk=object_id)))
        return redirect(reverse('admin:data_searchreindexjob_changelist'))

    @display(description='Status', label=REINDEX_STATUS_COLORS)
    def display_status(self, obj):
        return obj.status, obj.get_status_display()

    @display(description='Progress')
    def display_progress(self, obj):
        if not obj.total:
            return '—'
        return f'{obj.indexed:,} / {obj.total:,} ({obj.progress_percent}%)'

    @display(description='Duration')
    def display_duration(self, obj):
        if not obj.started_at:
            return '—'
        seconds = int(((obj.finished_at or datetime.now(timezone.utc)) - obj.started_at).total_seconds())
        return f'{seconds // 60}m {seconds % 60}s' if seconds >= 60 else f'{seconds}s'


for model in (User, Group):
    try:
        admin.site.unregister(model)
    except admin.sites.NotRegistered:
        pass


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    pass


try:
    admin.site.unregister(TokenProxy)
except admin.sites.NotRegistered:
    pass


@admin.register(TokenProxy)
class TokenProxyAdmin(DRFTokenAdmin, ModelAdmin):
    readonly_fields = ("key", "created")

    def get_fields(self, request, obj=None):
        if obj:
            return ("user", "key", "created")
        return ("user",)


_original_get_urls = admin.AdminSite.get_urls

# --- Cloudflare Cache Analytics ---


def cf_analytics_view(request):
    has_credentials = bool(
        getattr(settings, "CF_ACCOUNT_ID", "") and
        getattr(settings, "CF_ANALYTICS_TOKEN", "")
    )
    context = {
        **admin.site.each_context(request),
        "title": "Cloudflare Cache Analytics",
        "has_credentials": has_credentials,
    }
    return TemplateResponse(request, "admin/cf_analytics.html", context)


def cf_analytics_data_json(request):
    account_id = getattr(settings, "CF_ACCOUNT_ID", "")
    token = getattr(settings, "CF_ANALYTICS_TOKEN", "")
    if not account_id or not token:
        return JsonResponse({"error": "CF_ACCOUNT_ID and CF_ANALYTICS_TOKEN not configured."}, status=503)

    # Supported ranges → (WHERE interval, bucket interval, bucket unit label)
    # Analytics Engine SQL API uses ClickHouse-style INTERVAL syntax: INTERVAL '10' MINUTE
    RANGES = {
        "10m": ("'10' MINUTE", "'1' MINUTE", "minute"),
        "30m": ("'30' MINUTE", "'1' MINUTE", "minute"),
        "1h":  ("'1' HOUR",    "'1' MINUTE", "minute"),
        "6h":  ("'6' HOUR",    "'5' MINUTE", "minute"),
        "24h": ("'24' HOUR",   "'1' HOUR",   "hour"),
        "7d":  ("'7' DAY",     "'1' HOUR",   "hour"),
        "30d": ("'30' DAY",    "'1' DAY",    "day"),
    }
    range_key = request.GET.get("range", "24h")
    if range_key not in RANGES:
        range_key = "24h"
    where_interval, bucket_interval, unit = RANGES[range_key]

    sql = (
        "SELECT"
        f" toStartOfInterval(timestamp, INTERVAL {bucket_interval}) AS ts,"
        " SUM(double1) AS worker_hits,"
        " SUM(double2) AS cdn_hits,"
        " SUM(double3) AS origin_hits,"
        " SUM(double4) AS search_hits"
        " FROM cache_analytics"
        f" WHERE timestamp >= NOW() - INTERVAL {where_interval}"
        " GROUP BY ts ORDER BY ts ASC"
    )

    sql_endpoint = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/analytics_engine/sql"

    try:
        req = urllib.request.Request(
            sql_endpoint,
            data=sql.encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "text/plain",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode()[:500]
        except Exception:
            pass
        return JsonResponse({"error": f"CF API HTTP {e.code}: {e.reason}", "detail": body}, status=502)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)

    rows = data.get("data", [])
    if not rows:
        # No data yet — Worker hasn't written any data points
        now = datetime.now(timezone.utc)
        return JsonResponse({
            "series": [],
            "totals": {"worker": 0, "cdn": 0, "origin": 0, "search": 0, "total": 0},
            "unit": unit,
            "range": range_key,
            "from": "",
            "to": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "message": "No analytics data yet. Deploy the Cloudflare Worker and traffic will populate within ~60 s.",
        })

    series = []
    for row in rows:
        # Timestamps come as "YYYY-MM-DD HH:MM:SS" — convert to ISO 8601 for JS Date()
        ts_raw = row.get("ts", "")
        ts_iso = ts_raw.replace(" ", "T") + "Z" if ts_raw and "T" not in ts_raw else ts_raw
        series.append({
            "ts": ts_iso,
            "worker": int(float(row.get("worker_hits") or 0)),
            "cdn":    int(float(row.get("cdn_hits")    or 0)),
            "origin": int(float(row.get("origin_hits") or 0)),
            "search": int(float(row.get("search_hits") or 0)),
        })

    total_worker = sum(s["worker"] for s in series)
    total_cdn    = sum(s["cdn"]    for s in series)
    total_origin = sum(s["origin"] for s in series)
    total_search = sum(s["search"] for s in series)
    total_all    = total_worker + total_cdn + total_origin + total_search

    now = datetime.now(timezone.utc)
    return JsonResponse({
        "series": series,
        "totals": {
            "worker": total_worker,
            "cdn":    total_cdn,
            "origin": total_origin,
            "search": total_search,
            "total":  total_all,
        },
        "unit":  unit,
        "range": range_key,
        "from":  series[0]["ts"] if series else "",
        "to":    now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    })


# --- App Analytics (PostHog) ---


def app_analytics_view(request):
    context = {
        **admin.site.each_context(request),
        "title": "App Analytics",
        "has_credentials": posthog.configured(),
    }
    return TemplateResponse(request, "admin/app_analytics.html", context)


def app_analytics_data_json(request):
    if not posthog.configured():
        return JsonResponse({"error": "POSTHOG_PERSONAL_API_KEY and POSTHOG_PROJECT_ID not configured."}, status=503)
    range_key = request.GET.get("range", "24h")
    platform = request.GET.get("platform", "all")
    if range_key not in posthog.RANGES or platform not in posthog.PLATFORMS:
        return JsonResponse({"error": "Unknown range or platform."}, status=400)
    try:
        data = posthog.build(range_key, request.GET.get("hide_test") != "0", platform)
    except posthog.PostHogError as e:
        return JsonResponse({"error": str(e)}, status=502)
    titles = dict(News.objects.filter(
        id__in=[a["id"] for a in data["articles"] if a["id"].isdigit()]
    ).values_list("id", "title"))
    for a in data["articles"]:
        a["title"] = titles.get(int(a["id"])) if a["id"].isdigit() else None
    return JsonResponse(data)


def _patched_get_urls(self):
    custom = [
        path('cache-dashboard/', self.admin_view(cache_dashboard_view), name='cache_dashboard'),
        path('cache-dashboard/stats/<str:key>/', self.admin_view(cache_stats_json), name='cache_dashboard_stats'),
        path('cache-dashboard/warm/<str:key>/', self.admin_view(cache_warm_json), name='cache_dashboard_warm'),
        path('cache-dashboard/flush/<str:key>/', self.admin_view(cache_flush_json), name='cache_dashboard_flush'),
        path('cache-dashboard/metadata/stats/', self.admin_view(metadata_stats_json), name='cache_dashboard_metadata_stats'),
        path('cache-dashboard/metadata/flush/', self.admin_view(metadata_flush_json), name='cache_dashboard_metadata_flush'),
        path('cache-dashboard/metadata/rebuild/', self.admin_view(metadata_rebuild_json), name='cache_dashboard_metadata_rebuild'),
        path('dashboard/content-stats/', self.admin_view(content_stats_json), name='dashboard_content_stats'),
        path('cf-analytics/', self.admin_view(cf_analytics_view), name='cf_analytics'),
        path('cf-analytics/data/', self.admin_view(cf_analytics_data_json), name='cf_analytics_data'),
        path('app-analytics/', self.admin_view(app_analytics_view), name='app_analytics'),
        path('app-analytics/data/', self.admin_view(app_analytics_data_json), name='app_analytics_data'),
    ]
    return custom + _original_get_urls(self)

admin.AdminSite.get_urls = _patched_get_urls


AUTOREGISTER_MODELS = (
    Divisions,
    Sourcealias,
    Topics,
    Extradetails,
    Timelines,
)
for model in AUTOREGISTER_MODELS:
    try:
        admin_class = type(
            f'{model.__name__}Admin',
            (ModelAdmin,),
            {
                'list_display': [f.name for f in model._meta.fields[:6]],
                'search_fields': [
                    f.name for f in model._meta.fields
                    if f.get_internal_type() in ('CharField', 'TextField')
                ][:3],
                'list_per_page': 25,
            }
        )
        admin.site.register(model, admin_class)
    except admin.sites.AlreadyRegistered:
        pass
