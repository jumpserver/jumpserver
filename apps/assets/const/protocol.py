from typing import TypeGuard, TypedDict

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.models import ChoicesMixin
from common.decorators import cached_method
from .base import FillType

__all__ = [
    'Protocol',
    'RDS_LOAD_BALANCE_OPTION_PREFIX',
    'RDS_ROUTING_TOKEN_PREFIXES',
    'is_valid_rdp_load_balance_info',
]

RDS_LOAD_BALANCE_OPTION_PREFIX = 'loadbalanceinfo:s:'
RDS_ROUTING_TOKEN_PREFIXES = ('tsv://', 'Cookie: msts=', 'mth://')


def is_valid_rdp_load_balance_info(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= 4096
        and value.isprintable()
        and any(
            value.startswith(prefix) and len(value) > len(prefix)
            for prefix in RDS_ROUTING_TOKEN_PREFIXES
        )
    )


class ProtocolOption(TypedDict):
    label: str
    value: str


class Protocol(ChoicesMixin, models.TextChoices):
    ssh = 'ssh', 'SSH'
    sftp = 'sftp', 'SFTP'
    rdp = 'rdp', 'RDP'
    telnet = 'telnet', 'Telnet'
    vnc = 'vnc', 'VNC'
    svnc = 'svnc', 'SVNC'
    winrm = 'winrm', 'WinRM'
    ldap = 'ldap', 'LDAP'

    mysql = 'mysql', 'MySQL'
    mariadb = 'mariadb', 'MariaDB'
    oracle = 'oracle', 'Oracle'
    postgresql = 'postgresql', 'PostgreSQL'
    sqlserver = 'sqlserver', 'SQLServer'
    db2 = 'db2', 'DB2'
    dameng = 'dameng', 'Dameng'
    clickhouse = 'clickhouse', 'ClickHouse'
    redis = 'redis', 'Redis'
    mongodb = 'mongodb', 'MongoDB'

    k8s = 'k8s', 'K8s'
    http = 'http', 'HTTP(s)'

    chatgpt = 'chatgpt', 'ChatGPT'

    @classmethod
    def device_protocols(cls):
        return {
            cls.ssh: {
                'port': 22,
                'secret_types': ['password', 'ssh_key', 'ssh_certificate'],
                'setting': {
                    'old_ssh_version': {
                        'type': 'bool',
                        'default': False,
                        'label': _('Old SSH version'),
                        'help_text': _('Old SSH version like openssh 5.x or 6.x')
                    },
                    'nc': {
                        'type': 'bool',
                        'default': False,
                        'label': 'Netcat (nc)',
                        'help_text': _('Netcat help text')
                    }
                }
            },
            cls.sftp: {
                'port': 22,
                'secret_types': ['password', 'ssh_key', 'ssh_certificate'],
                'setting': {
                    'sftp_home': {
                        'type': 'str',
                        'default': '/tmp',
                        'label': _('SFTP root'),
                        'help_text': _(
                            'SFTP root directory, Support variable: <br>'
                            '- ${ACCOUNT} The connected account username <br>'
                            '- ${HOME} The home directory of the connected account <br>'
                            '- ${USER} The username of the user'
                        )
                    }
                }
            },
            cls.rdp: {
                'port': 3389,
                'secret_types': ['password'],
                'setting': {
                    'console': {
                        'type': 'bool',
                        'default': False,
                        'label': _('Console'),
                        'help_text': _("Connect to console session")
                    },
                    'security': {
                        'type': 'choice',
                        'choices': [('any', _('Any')), ('rdp', 'RDP'), ('tls', 'TLS'), ('nla', 'NLA')],
                        'default': 'any',
                        'label': _('Security'),
                        'help_text': _("Security layer to use for the connection:<br>"
                                       "Any<br>"
                                       "Automatically select the security mode based on the security protocols "
                                       "supported by both the client and the server<br>"
                                       "RDP<br>"
                                       "Legacy RDP encryption. This mode is generally only used for older Windows "
                                       "servers or in cases where a standard Windows login screen is desired<br>"
                                       "TLS<br>"
                                       "RDP authentication and encryption implemented via TLS.<br>"
                                       "NLA<br>"
                                       "This mode uses TLS encryption and requires the username and password "
                                       "to be given in advance")
                    },
                    'ad_domain': {
                        'type': 'str',
                        'required': False,
                        'default': '',
                        'label': _('AD domain')
                    },
                    'load_balance_info': {
                        'type': 'str',
                        'required': False,
                        'default': '',
                        'label': _('RDS load balancing information'),
                        'help_text': _(
                            '*Enter the value after <code>loadbalanceinfo:s:</code> '
                            'in the RDS collection RDP file.<br>'
                            'Example <code>tsv://MS Terminal Services Plugin.1.RDS-Lab</code>'
                        ),
                    }
                }
            },
            cls.vnc: {
                'port': 5900,
                'secret_types': ['password'],
            },
            cls.svnc: {
                'port': 5922,
                'secret_types': ['password'],
                'setting': {
                    'vnc_port': {
                        'type': 'int',
                        'default': 5900,
                        'min_value': 1,
                        'max_value': 65535,
                        'label': _('Local VNC port'),
                        'help_text': _('VNC port on the JumpVNC agent loopback address.'),
                    },
                },
            },
            cls.telnet: {
                'port': 23,
                'secret_types': ['password'],
                'setting': {
                    'username_prompt': {
                        'type': 'str',
                        'default': 'username:|login:',
                        'label': _('Username prompt'),
                        'help_text': _('We will send username when we see this prompt')
                    },
                    'password_prompt': {
                        'type': 'str',
                        'default': 'password:',
                        'label': _('Password prompt'),
                        'help_text': _('We will send password when we see this prompt')
                    },
                    'success_prompt': {
                        'type': 'str',
                        'default': 'success|成功|#|>|\\$',
                        'label': _('Success prompt'),
                        'help_text': _('We will consider login success when we see this prompt')
                    }
                }
            },
            cls.winrm: {
                'port': 5985,
                'secret_types': ['password'],
                'setting': {
                    'file_transfer_root': {
                        'type': 'str',
                        'default': 'home',
                        'label': _('WinRM file transfer root'),
                        'help_text': _('Absolute Windows directory; home uses the connected account home directory.'),
                    },
                    'use_ssl': {
                        'type': 'bool',
                        'default': False,
                        'label': _('Use SSL')
                    },
                    'allow_invalid_cert': {
                        'type': 'bool',
                        'default': False,
                        'label': _('Allow invalid certificate'),
                    },
                }
            },
            cls.ldap: {
                'port': 636,
                'secret_types': ['password'],
                'setting': {
                    'security': {
                        'type': 'choice',
                        'choices': [('ldaps', 'LDAPS'), ('starttls', 'StartTLS')],
                        'default': 'ldaps',
                        'label': _('Security'),
                        'help_text': _(
                            'LDAPS encrypts the connection from the start, usually on port 636. '
                            'StartTLS upgrades a plain LDAP connection before binding, usually on port 389'
                        )
                    },
                    'allow_invalid_cert': {
                        'type': 'bool',
                        'default': False,
                        'label': _('Allow invalid certificate'),
                    },
                    'tls_server_name': {
                        'type': 'str',
                        'required': False,
                        'default': '',
                        'label': _('TLS server name'),
                        'help_text': _(
                            'The name in the server certificate, such as dc01.example.com. '
                            'Used for SNI and certificate name validation; defaults to the asset address'
                        )
                    },
                    'ca_cert': {
                        'type': 'text',
                        'required': False,
                        'default': '',
                        'label': _('CA certificate'),
                        'help_text': _(
                            'PEM encoded CA certificates used to validate the server certificate; '
                            'the system trust store is used when empty'
                        )
                    },
                }
            },
        }

    @classmethod
    def database_protocols(cls):
        return {
            cls.mysql: {
                'port': 3306,
                'setting': {},
                'required': True,
                'secret_types': ['password'],
            },
            cls.mariadb: {
                'port': 3306,
                'required': True,
                'secret_types': ['password'],
            },
            cls.postgresql: {
                'port': 5432,
                'required': True,
                'secret_types': ['password'],
                'xpack': True
            },
            cls.oracle: {
                'port': 1521,
                'required': True,
                'secret_types': ['password'],
                'xpack': True,
                'setting': {
                    'sysdba': {
                        'type': 'bool',
                        'default': False,
                        'label': _('SYSDBA'),
                        'help_text': _('Connect as SYSDBA')
                    },
                    'change_secret_with_old_password': {
                        'type': 'bool',
                        'default': False,
                        'label': _('Use old password when changing password'),
                        'help_text': _(
                            'Use the currently managed password in the Oracle '
                            'REPLACE clause when changing passwords'
                        )
                    },
                }
            },
            cls.sqlserver: {
                'port': 1433,
                'required': True,
                'secret_types': ['password'],
                'xpack': True,
                'setting': {
                    'version': {
                        'type': 'choice',
                        'choices': [('>=2014', '>= 2014'), ('<2014', '< 2014')],
                        'default': '>=2014',
                        'label': _('Version'),
                        'help_text': _('SQL Server version, Different versions have different connection drivers')
                    },
                    'encrypt': {
                        'type': 'bool',
                        'default': True,
                        'label': _('Encrypt'),
                        'help_text': _('Whether to use TLS encryption.')
                    }
                }
            },
            cls.db2: {
                'port': 50000,
                'required': True,
                'secret_types': ['password'],
                'xpack': True,
            },
            cls.dameng: {
                'port': 5236,
                'required': True,
                'secret_types': ['password'],
                'xpack': True,
            },
            cls.clickhouse: {
                'port': 9000,
                'required': True,
                'secret_types': ['password'],
                'xpack': True,
            },
            cls.mongodb: {
                'port': 27017,
                'required': True,
                'secret_types': ['password'],
                'setting': {
                    'auth_source': {
                        'type': 'str',
                        'default': 'admin',
                        'label': _('Auth source'),
                        'help_text': _('The database to authenticate against')
                    },
                    'connection_options': {
                        'type': 'str',
                        'default': '',
                        'label': _('Connect options'),
                        'help_text': _('The connection specific options eg. retryWrites=false&retryReads=false')
                    }
                }
            },
            cls.redis: {
                'port': 6379,
                'required': True,
                'secret_types': ['password'],
                'setting': {
                    'auth_username': {
                        'type': 'bool',
                        'default': False,
                        'label': _('Auth username')
                    },
                    'enable_cluster_mode': {
                        'type': 'bool',
                        'default': False,
                        'label': _('Enable cluster mode'),
                        'help_text': _('Enable if this Redis instance is part of a cluster')
                    },
                }
            },
        }

    @classmethod
    def cloud_protocols(cls):
        return {
            cls.k8s: {
                'port': 443,
                'port_from_addr': True,
                'required': True,
                'secret_types': ['token'],
                'setting': {
                    'namespace': {
                        'type': 'str',
                        'required': False,
                        'default': '',
                        'label': _('Namespace')
                    },
                    'allow_invalid_cert': {
                        'type': 'bool',
                        'default': True,
                        'label': _('Ignore certificate verification (insecure)'),
                    },
                }
            },
            cls.http: {
                'port': 80,
                'port_from_addr': True,
                'secret_types': ['password', 'access_key'],
                'setting': {
                    'safe_mode': {
                        'type': 'bool',
                        'default': False,
                        'label': _('Safe mode'),
                        'help_text': _(
                            'When safe mode is enabled, some operations will be disabled, such as: '
                            'New tab, right click, visit other website, etc.'
                        )
                    },
                    'autofill': {
                        'label': _('Autofill'),
                        'type': 'choice',
                        'choices': FillType.choices,
                        'default': 'basic',
                    },
                    'username_selector': {
                        'type': 'str',
                        'default': 'name=username',
                        'label': _('Username selector')
                    },
                    'password_selector': {
                        'type': 'str',
                        'default': 'name=password',
                        'label': _('Password selector')
                    },
                    'submit_selector': {
                        'type': 'str',
                        'default': 'type=submit',
                        'label': _('Submit selector')
                    },
                    'interactive_selector': {
                        'type': 'str',
                        'required': False,
                        'default': '',
                        'label': _('Interactive selector'),
                        'help_text': _('Optional interactive verification area, e.g. css=#mfa-dialog. Exclude credentials and password visibility controls.')
                    },
                    'success_selector': {
                        'type': 'str',
                        'required': False,
                        'default': '',
                        'label': _('Success selector'),
                        'help_text': _(
                            'Selector for an element that appears only after a successful login, e.g. css=#dashboard. '
                            'Required for basic autofill.'
                        )
                    },
                    'script': {
                        'type': 'text',
                        'default': [],
                        'label': _('Script'),
                    }
                }
            },
        }

    @classmethod
    def gpt_protocols(cls):
        protocols = {
            cls.chatgpt: {
                'port': 443,
                'required': True,
                'port_from_addr': True,
                'secret_types': ['api_key'],
                'setting': {
                    'api_mode': {
                        'type': 'choice',
                        'default': 'gpt-4o-mini',
                        'label': _('API mode'),
                        'choices': [
                            ('gpt-4o-mini', 'GPT-4o-mini'),
                            ('gpt-4o', 'GPT-4o'),
                            ('gpt-4-turbo', 'GPT-4 Turbo'),
                        ]
                    }
                }
            }
        }
        return protocols

    @classmethod
    @cached_method(ttl=600)
    def settings(cls):
        return {
            **cls.device_protocols(),
            **cls.database_protocols(),
            **cls.cloud_protocols(),
            **cls.gpt_protocols(),
        }

    @classmethod
    def protocols(cls, *, keyword: str = '', limit: int | None = None) -> list[ProtocolOption]:
        # Only the built-in settings are static. Read custom names on each
        # request so changes made in another worker are visible immediately.
        labels = {}
        keyword = keyword.casefold()
        xpack_enabled = settings.XPACK_ENABLED
        for protocol, config in cls.settings().items():
            if not xpack_enabled and config.get('xpack', False):
                continue
            if keyword and keyword not in protocol.value.casefold() and keyword not in protocol.label.casefold():
                continue
            labels[protocol.value] = protocol.label
            if limit is not None and len(labels) >= limit:
                return [{'label': label, 'value': value} for value, label in labels.items()]

        from assets.models.platform import PlatformProtocol
        custom = PlatformProtocol.objects.filter(platform__category='custom')
        if keyword:
            custom = custom.filter(name__icontains=keyword)
        if limit is not None:
            custom = custom.exclude(name__in=[*labels, '']).order_by('name')
        custom_protocols = custom.values_list('name', flat=True).distinct()
        if limit is not None:
            custom_protocols = custom_protocols[:limit - len(labels)]
        for name in custom_protocols:
            if name and name not in labels:
                labels[name] = name[0].upper() + name[1:]
        return [{'label': label, 'value': value} for value, label in labels.items()]

    @classmethod
    @cached_method(ttl=600)
    def xpack_protocols(cls):
        return [
            protocol for protocol, config in cls.settings().items()
            if config.get('xpack', False)
        ]

    @classmethod
    def protocol_secret_types(cls):
        configs = cls.settings()
        return {
            protocol: configs[protocol]['secret_types'] or ['password']
            for protocol in configs
        }
