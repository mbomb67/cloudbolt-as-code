from django.urls import path

from . import views

xui_urlpatterns = [
    path(
        "rag-sandbox/<int:resource_id>/upload/",
        views.upload,
        name="rag_sandbox_upload",
    ),
]
