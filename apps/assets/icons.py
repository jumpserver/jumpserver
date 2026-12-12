"""Platform icon catalog and bounded image uploads."""
import base64
import binascii
import hashlib
import io
import warnings
from uuid import uuid4

from django.core.files.base import ContentFile
from django.templatetags.static import static
from django.utils.translation import gettext as _
from rest_framework.exceptions import ValidationError


MAX_ICON_UPLOAD_BYTES = 1024 * 1024


def decode_icon_upload(value: str | None) -> ContentFile | str:
    """Decode a JSON image upload and discard metadata and non-image payloads."""
    if value is None:
        return ''
    header, separator, encoded = value.partition(',')
    if (not separator or header not in (
            'data:image/png;base64', 'data:image/jpeg;base64', 'data:image/webp;base64',
    ) or len(encoded) > 4 * ((MAX_ICON_UPLOAD_BYTES + 2) // 3)):
        raise ValidationError(_('Upload a PNG, JPEG or WebP image no larger than 1 MB.'))
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_ICON_UPLOAD_BYTES:
            raise ValueError('Image too large')
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw), formats=('PNG', 'JPEG', 'WEBP')) as image:
                if image.width * image.height > 4 * 1024 * 1024:
                    raise ValueError('Too many pixels')
                normalized = ImageOps.exif_transpose(image).convert('RGBA')
                normalized.thumbnail((256, 256), Image.Resampling.LANCZOS)
                normalized.info.clear()
                output = io.BytesIO()
                normalized.save(output, format='PNG')
    except (binascii.Error, ValueError, OSError, UnidentifiedImageError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValidationError(_('Upload a valid PNG, JPEG or WebP image with at most 4 megapixels.'))
    data = output.getvalue()
    return ContentFile(data, name=f'{hashlib.sha256(data).hexdigest()[:16]}-{uuid4().hex}.png')


PLATFORM_ICONS = {
    'linux': ('Linux', 'linux.e426d9785c73.png'),
    'windows': ('Windows', 'windows.3f33345302de.png'),
    'macos': ('macOS', 'macos.42a78c530081.svg'),
    'bsd': ('BSD', 'bsd.4e5c0d0e5765.png'),
    'gateway': ('Gateway', 'gateway.dd3fb0c64fc8.png'),
    'mysql': ('MySQL', 'mysql.38e9e2431824.png'),
    'mariadb': ('MariaDB', 'mariadb.f33f8fc331ac.png'),
    'oracle': ('Oracle', 'oracle.3d8373755afe.png'),
    'postgresql': ('PostgreSQL', 'postgresql.681bb65f9698.png'),
    'sqlserver': ('SQL Server', 'sqlserver.93fc5eb648de.png'),
    'redis': ('Redis', 'redis.070066f6e20f.png'),
    'mongodb': ('MongoDB', 'mongodb.a72d221ddd77.png'),
    'db2': ('DB2', 'db2.babd0f0b8e4f.png'),
    'clickhouse': ('ClickHouse', 'clickhouse.f83e1cd19a0f.png'),
    'oceanbase': ('OceanBase', 'oceanbase.e5fe5f5df118.svg'),
    'website': ('Website', 'website.98c13c2599cd.png'),
    'k8s': ('Kubernetes', 'k8s.515c8bcd498f.png'),
    'vmware': ('VMware', 'vmware.197012956ecd.png'),
    'device': ('Device', 'device.650cc1d0d9b3.png'),
    'gpt': ('GPT', 'gpt.60357d348a73.png'),
    'dameng': ('Dameng', 'dameng.be09a03c52a1.png'),
    'h3c': ('H3C', 'h3c.526b5ff64e0b.png'),
    'huawei': ('Huawei', 'huawei.abfcbbe4fa7a.png'),
    'cisco': ('Cisco', 'cisco.3261ff2e52e1.svg'),
    'ubuntu': ('Ubuntu', 'ubuntu.05908333dce0.svg'),
    'debian': ('Debian', 'debian.a4772536243a.svg'),
    'rockylinux': ('Rocky Linux', 'rockylinux.df497d30ad8e.svg'),
    'almalinux': ('AlmaLinux', 'almalinux.4e10beef0a60.svg'),
    'fedora': ('Fedora', 'fedora.dafd9d19355d.svg'),
    'centos': ('CentOS', 'centos.a0e28a0ca3a0.svg'),
    'redhat': ('Red Hat', 'redhat.266454a3b820.svg'),
    'archlinux': ('Arch Linux', 'archlinux.1d45fa365b83.svg'),
    'opensuse': ('openSUSE', 'opensuse.4bf06439a0f0.svg'),
    'ruijie': ('Ruijie / 锐捷', 'ruijie.56bbca0a0b41.svg'),
    'host': ('Host', 'host.f89d91b53d10.svg'),
    'database': ('Database', 'database.d9171a0ee038.svg'),
    'cloud': ('Cloud', 'cloud.9fa4c7572598.svg'),
    'custom': ('Custom', 'custom.dc50cbf0f61f.svg'),
}

CATEGORY_ICONS = {
    'host': 'host', 'database': 'database', 'device': 'device',
    'cloud': 'cloud', 'web': 'website', 'custom': 'custom',
    'gpt': 'gpt', 'ds': 'windows',
}
TYPE_ICONS = {
    **{('host', key): 'linux' for key in ('linux', 'unix', 'other')},
    ('host', 'windows'): 'windows',
    ('host', 'macos'): 'macos',
    **{('database', key): key for key in (
        'mysql', 'mariadb', 'postgresql', 'oracle', 'sqlserver', 'redis',
        'mongodb', 'dameng', 'db2', 'clickhouse', 'oceanbase',
    )},
    **{('device', key): key for key in ('cisco', 'huawei', 'h3c')},
    ('cloud', 'k8s'): 'k8s',
}
BUILTIN_ICONS = {
    ('host', 'unix', 'macOS'): 'macos',
    ('host', 'unix', 'BSD'): 'bsd',
    ('host', 'linux', 'Gateway'): 'gateway',
    ('cloud', 'private', 'Vmware-vSphere'): 'vmware',
}


def icon_url(icon):
    return static('img/platforms/' + PLATFORM_ICONS[icon][1])
