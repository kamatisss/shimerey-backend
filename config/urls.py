"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from django.conf.urls.static import static
from django.http import JsonResponse
from apps.library.signout import SessionTokenRefreshView
from apps.library.views_api import CustomTokenObtainPairView
from config.health import health

def api_root(request):
    return JsonResponse({
        "message": "Welcome to the Capstone Backend API",
        "status": "healthy",
        "endpoints": {
            "admin": "/admin/",
            "api": "/api/",
            "token_obtain": "/api/token/",
            "token_refresh": "/api/token/refresh/"
        }
    })

urlpatterns = [
    path('', api_root, name='api-root'),
    path('health', health, name='health'),   # Render's health check: server + database
    path('health/', health),
    path('admin/', admin.site.urls),
    path('api/token/', CustomTokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/token/refresh/', SessionTokenRefreshView.as_view(), name='token_refresh'),   # refuses signed-out sessions
    path('api/', include('apps.library.urls')),
]
if settings.MEDIA_ON_R2:
    # Uploads live in Cloudflare R2: old "/media/…" links (saved in designs, depth maps) redirect there
    from apps.library.media_redirect import media_redirect
    urlpatterns += [re_path(r'^media/(?P<path>.+)$', media_redirect, name='media-redirect')]
elif settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
