from django.urls import path

from ..views.msg import FlashMessageMsgView

app_name = 'common'

urlpatterns = [
    # login
    path('flash-message/', FlashMessageMsgView.as_view(), name='flash-message'),
]