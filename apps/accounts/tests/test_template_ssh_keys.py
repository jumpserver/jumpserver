from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from accounts.automations.push_account.manager import PushAccountManager
from accounts.models import Account, AccountTemplate
from accounts.serializers.account.account import (
    AccountCreateUpdateSerializerMixin, AccountDetailSerializer, AccountSecretSerializer,
)
from accounts.serializers.account.template import (
    AccountDetailTemplateSerializer, AccountTemplateSecretSerializer, AccountTemplateSerializer, SSHKeyRulesSerializer,
)
from common.utils import parse_ssh_private_key_str, parse_ssh_public_key_str


@override_settings(SECURITY_DISABLE_VIEW_SECRET=False)
class TemplateSSHKeyTests(SimpleTestCase):
    def template(self, **kwargs: object) -> AccountTemplate:
        return AccountTemplate(secret_type='ssh_key', secret_strategy='random', **kwargs)

    def test_generated_keys_match_push_and_view(self) -> None:
        for algorithm, sizes in [('rsa', (2048, 3072, 4096)), ('ecdsa', (256, 384, 521)), ('ed25519', (None,))]:
            for bits in sizes:
                with self.subTest(algorithm=algorithm, bits=bits):
                    rules = {'algorithm': algorithm}
                    if bits:
                        rules['bits'] = bits
                    serializer = SSHKeyRulesSerializer(data=rules)
                    self.assertTrue(serializer.is_valid(), serializer.errors)
                    template = self.template(ssh_key_rules=serializer.validated_data)
                    template.secret = template.get_secret()
                    info = template.secret_spec_info
                    self.assertEqual(info['ssh_key_bits'], bits or 256)
                    expected = f'ecdsa-sha2-nistp{bits}' if algorithm == 'ecdsa' else f'ssh-{algorithm}'
                    self.assertEqual(info['ssh_key_algorithm'], expected)
                    self.assertTrue(info['ssh_key_fingerprint_sha256'])
                    normalized = parse_ssh_private_key_str(template.secret.encode())
                    pushed = PushAccountManager.generate_public_key(normalized)
                    self.assertEqual(info['public_key'].split(), pushed.split()[:2])

    def test_defaults_and_invalid_parameters(self) -> None:
        self.assertEqual(self.template().ssh_key_rules, {'algorithm': 'rsa', 'bits': 2048})
        for algorithm, bits in (('rsa', 2048), ('ecdsa', 256), ('ed25519', None)):
            rules = SSHKeyRulesSerializer(data={'algorithm': algorithm})
            self.assertTrue(rules.is_valid(), rules.errors)
            self.assertEqual(rules.validated_data.get('bits'), bits)
        for invalid in (
            {}, {'algorithm': 'dsa'}, {'algorithm': 'rsa', 'bits': 1024},
            {'algorithm': 'ecdsa', 'bits': 2048}, {'algorithm': 'ed25519', 'bits': 256},
        ):
            with self.subTest(rules=invalid):
                self.assertFalse(SSHKeyRulesSerializer(data=invalid, partial=True).is_valid())

    def test_only_active_rule_changes_rotate_the_key(self) -> None:
        previous = self.template(ssh_key_rules={'algorithm': 'ed25519'})
        template = self.template(ssh_key_rules=previous.ssh_key_rules, password_rules={'length': 24})
        template._state.adding = False
        template.secret = template.get_secret()
        old_public_key = template.public_key
        with patch.object(AccountTemplate.objects, 'filter') as query, \
                patch('accounts.models.template.BaseAccount.save') as save:
            query.return_value.first.return_value = previous
            template.save()
            self.assertEqual(parse_ssh_public_key_str(template.secret.encode()), old_public_key)
            template.ssh_key_rules = {'algorithm': 'ecdsa', 'bits': 384}
            template.save(update_fields=['comment'])
            self.assertEqual(parse_ssh_public_key_str(template.secret.encode()), old_public_key)
            template.save(update_fields=['ssh_key_rules'])
            self.assertIn('_secret', save.call_args.kwargs['update_fields'])
            self.assertEqual(template.secret_spec_info['ssh_key_algorithm'], 'ecdsa-sha2-nistp384')

    def test_account_uses_its_effective_key(self) -> None:
        template = self.template(ssh_key_rules={'algorithm': 'ed25519'})
        template.secret = template.get_secret()
        attrs = AccountCreateUpdateSerializerMixin.get_template_attr_for_account(template)
        account = Account(secret_type='ssh_key', secret=attrs['secret'])
        self.assertNotEqual(account.public_key, template.public_key)
        self.assertEqual(account.secret_spec_info['ssh_key_algorithm'], 'ssh-ed25519')
        follower = Account(secret_type='ssh_key', source='template', follow_template=True)
        with patch.object(follower, 'get_source_template', return_value=template):
            self.assertEqual(follower.secret_spec_info['public_key'], template.public_key)

    def test_key_only_in_secret_serializers(self) -> None:
        template = self.template(ssh_key_rules={'algorithm': 'ed25519'})
        template.secret = template.get_secret()
        account = Account(secret_type='ssh_key', secret=template.secret)
        for obj, detail, secret in (
            (template, AccountDetailTemplateSerializer, AccountTemplateSecretSerializer),
            (account, AccountDetailSerializer, AccountSecretSerializer),
        ):
            with self.subTest(model=type(obj).__name__):
                info = detail().fields['spec_info'].get_attribute(obj)
                self.assertIsInstance(info, dict)
                self.assertNotIn('public_key', info or {})
                field = secret().fields['spec_info']
                self.assertEqual((field.get_attribute(obj) or {})['public_key'], template.public_key)
                with override_settings(SECURITY_DISABLE_VIEW_SECRET=True):
                    self.assertNotIn('public_key', field.get_attribute(obj) or {})
        self.assertEqual(Account(secret_type='password', secret='example').secret_spec_info, {})


@override_settings(SECURITY_DISABLE_VIEW_SECRET=False)
class TemplateSSHKeyPersistenceTests(TestCase):
    def test_create_edit_and_rotate(self) -> None:
        serializer = AccountTemplateSerializer(data={
            'name': 'template-ssh-test', 'username': 'deploy',
            'secret_type': 'ssh_key', 'secret_strategy': 'random',
            'ssh_key_rules': {'algorithm': 'ed25519'},
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        template = serializer.save()
        template = AccountTemplate.objects.get(pk=template.pk)
        self.assertEqual(template.ssh_key_rules, {'algorithm': 'ed25519'})
        first = AccountTemplateSecretSerializer(template).data
        self.assertEqual(first['spec_info']['ssh_key_algorithm'], 'ssh-ed25519')
        self.assertNotIn('secret', AccountDetailTemplateSerializer(template).data)
        for patch_data in [
            {'comment': 'updated', 'ssh_key_rules': {'algorithm': 'ed25519'}},
            {'ssh_key_rules': {'algorithm': 'ecdsa', 'bits': 521}},
        ]:
            update = AccountTemplateSerializer(template, data=patch_data, partial=True)
            self.assertTrue(update.is_valid(), update.errors)
            update.save()
            template = AccountTemplate.objects.get(pk=template.pk)
            current = AccountTemplateSecretSerializer(template).data
            if 'comment' in patch_data:
                self.assertEqual(first['spec_info'], current['spec_info'])
            else:
                self.assertEqual(current['spec_info']['ssh_key_algorithm'], 'ecdsa-sha2-nistp521')
                self.assertEqual(current['spec_info']['public_key'], parse_ssh_public_key_str(current['secret'].encode()))
