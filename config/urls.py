from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from core.views import PasswordChange

urlpatterns = [
    path("login/", auth_views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("password/", PasswordChange.as_view(), name="password_change"),
    path("admin/", admin.site.urls),
    path("", include("core.urls")),
]
