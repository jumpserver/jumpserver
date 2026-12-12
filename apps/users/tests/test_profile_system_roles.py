from django.conf import settings
from django.test import TestCase
from django.utils.functional import SimpleLazyObject
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from rbac.builtin import BuiltinRole
from rbac.const import Scope
from rbac.models import Role, RoleBinding
from users.models import User
from users.serializers.profile import UserProfileSerializer


class ProfileSystemRolesTests(TestCase):
    admin: User
    member: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin, cls.member = User.objects.bulk_create([
            User(username='profile-admin', name='Admin', email='profile-admin@example.invalid'),
            User(username='profile-member', name='Member', email='profile-member@example.invalid'),
        ])
        for role in (BuiltinRole.system_admin, BuiltinRole.system_user):
            Role.objects.get_or_create(
                pk=role.id, defaults={'name': role.name, 'scope': Scope.system, 'builtin': True},
            )
        RoleBinding.objects_raw.bulk_create([
            RoleBinding(user=cls.admin, role_id=BuiltinRole.system_admin.id, scope=Scope.system),
            RoleBinding(user=cls.member, role_id=BuiltinRole.system_user.id, scope=Scope.system),
        ])

    def serializer(self, fields: str = 'avatar_url,is_superuser,system_roles') -> UserProfileSerializer:
        request = APIView().initialize_request(APIRequestFactory().get('/api/v1/users/profile/', {'fields': fields}))
        return UserProfileSerializer(context={'request': request})

    def test_each_user_uses_one_query_and_their_own_default_avatar(self) -> None:
        serializer = self.serializer()
        for user, role, avatar in (
            (self.admin, BuiltinRole.system_admin, 'admin.png'),
            (self.member, BuiltinRole.system_user, 'user.png'),
        ):
            with self.subTest(username=user.username), self.assertNumQueries(1):
                data = serializer.to_representation(user)
                self.assertEqual(data['avatar_url'], settings.STATIC_URL + 'img/avatar/' + avatar)
                self.assertEqual(data['is_superuser'], user is self.admin)
                self.assertEqual([str(item['id']) for item in data['system_roles']], [role.id])

    def test_next_request_reads_changed_bindings_on_the_same_user_instance(self) -> None:
        roles = self.admin.system_roles
        request = APIView().initialize_request(APIRequestFactory().get(
            '/api/v1/users/profile/', {'fields': 'avatar_url,is_superuser,system_roles'},
        ))
        serializer = UserProfileSerializer(SimpleLazyObject(lambda: self.admin), context={'request': request})
        with self.assertNumQueries(1):
            self.assertTrue(serializer.data['is_superuser'])
        self.assertIs(self.admin.system_roles, roles)
        RoleBinding.objects_raw.filter(user=self.admin).update(role_id=BuiltinRole.system_user.id)
        with self.assertNumQueries(1):
            data = self.serializer().to_representation(self.admin)
        self.assertFalse(data['is_superuser'])
        self.assertEqual(data['avatar_url'], settings.STATIC_URL + 'img/avatar/user.png')
        self.assertEqual([str(item['id']) for item in data['system_roles']], [BuiltinRole.system_user.id])

    def test_custom_avatar_preserves_file_binding_and_does_not_require_roles(self) -> None:
        self.admin.avatar.name = 'avatar/custom.png'
        avatar = self.admin.avatar
        with self.assertNumQueries(0):
            self.assertEqual(self.serializer('avatar_url').to_representation(self.admin)['avatar_url'], avatar.url)
        with self.assertNumQueries(1):
            self.assertEqual(self.serializer().to_representation(self.admin)['avatar_url'], avatar.url)
        self.assertIs(avatar.instance, self.admin)

    def test_preloaded_roles_do_not_issue_another_query(self) -> None:
        self.member.system_roles.cache_set(list(self.member.system_roles.all()))
        with self.assertNumQueries(0):
            data = self.serializer().to_representation(self.member)
            self.assertFalse(data['is_superuser'])
            self.assertEqual(len(data['system_roles']), 1)

    def test_profile_without_role_fields_does_not_request_roles(self) -> None:
        with self.assertNumQueries(0):
            data = self.serializer('username').to_representation(self.member)
        self.assertEqual(data, {'username': self.member.username})
