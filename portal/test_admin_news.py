from django.contrib import admin
from django.test import RequestFactory, TestCase
from django.utils import timezone

from portal.admin import NewsAdmin
from portal.models import News


class NewsAdminTests(TestCase):
    def test_news_image_and_classification_fields_are_editable(self):
        news = News.objects.create(
            title='Original title',
            summary='Original summary',
            source='https://example.com/news',
            imageurl='https://example.com/original.jpg',
            timestamp=timezone.now(),
        )
        model_admin = NewsAdmin(News, admin.site)
        form_class = model_admin.get_form(RequestFactory().get('/admin/'), news)

        self.assertTrue({'imageurl', 'categoryid', 'topic', 'divisionid'} <= set(form_class.base_fields))

        form = form_class(
            data={
                'title': news.title,
                'summary': news.summary,
                'source': news.source,
                'imageurl': 'https://example.com/updated.jpg',
                'categoryid': '',
                'topic': '',
                'divisionid': '',
                'timestamp': news.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                'score': '',
            },
            instance=news,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        news.refresh_from_db()
        self.assertEqual(news.imageurl, 'https://example.com/updated.jpg')
