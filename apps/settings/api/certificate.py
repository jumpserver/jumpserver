from rest_framework.views import APIView, Response

from rbac.permissions import RBACPermission
from ..certificates import CertificatePreviewSerializer


class CertificatePreviewAPI(APIView):
    serializer_class = CertificatePreviewSerializer
    permission_classes = (RBACPermission,)

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.summary)
