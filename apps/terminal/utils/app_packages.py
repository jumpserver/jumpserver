import os
import shutil

from django.core.files.storage import default_storage

from assets.const import AllTypes
from assets.models import Platform, PlatformPackage
from assets.utils.platform_package import sync_platform
from terminal.models import Applet, VirtualApp
from terminal.serializers import AppletSerializer, VirtualAppSerializer


def _sync_applet_platform(applet: Applet, path: str) -> Platform | None:
    if not PlatformPackage.source_exists(path):
        return None
    created_by = 'Applet:{}'.format(applet.name)
    instance = applet.get_related_platform()
    platform = sync_platform(
        path, instance=instance, created_by=created_by
    )

    if platform is None:
        return None

    # Applet is only the delivery vehicle. Once it contains automation,
    # persist it as a PlatformPackage and load methods from that package.
    methods = PlatformPackage.load_automation_methods(path)
    package = platform.package
    if not methods and package is None:
        return platform
    if package is None:
        package = PlatformPackage.objects.create(name=platform.name)
        platform.package = package
        platform.save(update_fields=['package'])
    package.persist(path)
    return platform


def _copy_package(path: str, destination: str) -> None:
    pkg_path = default_storage.path(destination)
    if os.path.exists(pkg_path):
        shutil.rmtree(pkg_path)
    shutil.copytree(path, pkg_path)


def install_applet(path: str, builtin: bool = True) -> tuple[Applet, AppletSerializer]:
    manifest = Applet.validate_pkg(path)
    name = manifest['name']
    instance = Applet.objects.filter(name=name).first()
    serializer = AppletSerializer(instance=instance, data=manifest)
    serializer.is_valid(raise_exception=True)
    applet = serializer.save(builtin=builtin)
    _sync_applet_platform(applet, path)
    _copy_package(path, f'applets/{name}')
    AllTypes.reload_automation_methods()
    return applet, serializer


def install_virtual_app(path: str) -> tuple[VirtualApp, VirtualAppSerializer]:
    manifest = VirtualApp.validate_pkg(path)
    name = manifest['name']
    instance = VirtualApp.objects.filter(name=name).first()
    serializer = VirtualAppSerializer(instance=instance, data=manifest)
    serializer.is_valid(raise_exception=True)
    app = serializer.save()
    _copy_package(path, f'virtual_apps/{name}')
    return app, serializer
