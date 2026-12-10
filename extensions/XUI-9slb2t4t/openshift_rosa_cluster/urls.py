from django.urls import path

from . import views

# Routes are openshift-rosa/<resource id>/..., one panel per tab.
xui_urlpatterns = [
    # HTML fragments the tabs load asynchronously
    path(
        "openshift-rosa/<int:resource_id>/machine-pools/",
        views.machine_pools_panel,
        name="openshift_rosa_machine_pools_panel",
    ),
    path(
        "openshift-rosa/<int:resource_id>/power-schedule/",
        views.power_schedule_panel,
        name="openshift_rosa_power_schedule_panel",
    ),
]
