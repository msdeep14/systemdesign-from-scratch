from django.conf import settings
from django.http import HttpResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.test import RequestFactory, SimpleTestCase, override_settings


class HttpsProxySettingsTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.csrf_middleware = CsrfViewMiddleware(lambda request: HttpResponse("ok"))

    def test_forwarded_proto_https_marks_request_secure(self):
        self.assertEqual(settings.SECURE_PROXY_SSL_HEADER, ("HTTP_X_FORWARDED_PROTO", "https"))
        request = self.factory.get("/", HTTP_X_FORWARDED_PROTO="https")
        self.assertTrue(request.is_secure())

        plain_request = self.factory.get("/")
        self.assertFalse(plain_request.is_secure())

    @override_settings(
        ALLOWED_HOSTS=["d123.cloudfront.net"],
        CSRF_TRUSTED_ORIGINS=["https://d123.cloudfront.net"],
    )
    def test_csrf_allows_trusted_cloudfront_https_origin(self):
        token = "a" * 32
        request = self.factory.post(
            "/users/login/",
            HTTP_HOST="d123.cloudfront.net",
            HTTP_ORIGIN="https://d123.cloudfront.net",
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_X_CSRFTOKEN=token,
        )
        request.COOKIES["csrftoken"] = token
        response = self.csrf_middleware.process_view(
            request, lambda req: HttpResponse("ok"), (), {}
        )
        self.assertIsNone(response)
