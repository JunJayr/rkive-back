from django.contrib import admin
from django.urls import path, include

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/', include('users.account_access')),
    path('api/', include('users.urls')),
]

# Uploaded signatures and academic documents are private. Serve them through
# the permission-checked API even in development.
