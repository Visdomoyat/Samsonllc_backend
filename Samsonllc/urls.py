"""
URL configuration for Samsonllc project — API-only backend.
Customer and admin UIs live in the React frontend.
"""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path


def api_root(_request):
    return JsonResponse({
        'service': 'Samsonllc API',
        'docs': {
            'health': '/api/health/',
            'auth': '/api/auth/session/',
            'storefront': '/api/products/',
            'admin': '/api/admin/',
        },
    })


urlpatterns = [
    path('', api_root, name='api_root'),
    path('api/', include('admin_app.api_urls')),
    path('django-admin/', admin.site.urls),
]

# User uploads (product images). Required when not using S3.
urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
