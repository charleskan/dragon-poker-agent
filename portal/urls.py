"""Django test/utility adapter. The interactive application is served by portal.api."""
from django.urls import path

from . import views
from .routes import OPERATIONS

urlpatterns = [
    path("", views.asset),
    path("assets/<str:name>", views.asset),
    *(path(pattern.lstrip("/").replace("{tid}", "<uuid:tid>"), op) for pattern, op in OPERATIONS),
]
