from django.urls import path

from . import views

urlpatterns = [
    path("gyms/", views.GymListCreateView.as_view()),
    path("gyms/sync/", views.GymSyncView.as_view()),
    path("gyms/<int:pk>/", views.GymDetailView.as_view()),
    path("gyms/<int:pk>/payments/", views.GymPaymentsView.as_view()),
    path("gyms/<int:pk>/payments/<int:request_id>/submit/", views.GymPaymentSubmitView.as_view()),
    path("clients/<int:pk>/gym-sync/", views.ClientGymSyncView.as_view()),
]
