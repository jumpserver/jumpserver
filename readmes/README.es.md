<div align="center">
  <a name="readme-top"></a>
  <a href="https://jumpserver.com" target="_blank"><img src="assets/jumpserver-logo.svg" alt="JumpServer" width="300" /></a>
  
## Plataforma PAM de código abierto (bastión)

Totalmente autoalojado. Funciona sin conexión. [Sin telemetría en tiempo de ejecución](../SECURITY.md#self-hosting-and-installation-statistics).

[![][license-shield]][license-link]
[![][docs-shield]][docs-link]
[![][deepwiki-shield]][deepwiki-link]
[![][discord-shield]][discord-link]
[![][docker-shield]][docker-link]
[![][github-release-shield]][github-release-link]
[![][github-stars-shield]][github-stars-link]

[English](/README.md) · [中文(简体)](/readmes/README.zh-hans.md) · [中文(繁體)](/readmes/README.zh-hant.md) · [日本語](/readmes/README.ja.md) · [Português (Brasil)](/readmes/README.pt-br.md) · [Español](/readmes/README.es.md) · [Français](/readmes/README.fr.md) · [Русский](/readmes/README.ru.md) · [한국어](/readmes/README.ko.md) · [Tiếng Việt](/readmes/README.vi.md)

</div>

<br/>

## ¿Qué es JumpServer?

JumpServer es una plataforma de gestión de accesos privilegiados (PAM) de código abierto con funciones de IA. Ofrece a los equipos de DevOps y TI un espacio de trabajo unificado para acceder de forma segura a SSH, RDP, Kubernetes, bases de datos, sitios web, RemoteApp, VirtualApp y otros recursos.

<img alt="Diagrama de arquitectura de JumpServer" src="assets/jumpserver-architecture.gif" />

JumpServer utiliza [Codacy](https://www.codacy.com/) para analizar las pull requests y, en cada lanzamiento, escanear las imágenes de contenedores en busca de problemas de seguridad.

## Inicio rápido

Prepare un servidor Linux de 64 bits limpio, con al menos 4 núcleos de CPU y 8 GB de RAM.

```sh
curl -sSL https://github.com/jumpserver/jumpserver/releases/latest/download/quick_start.sh | bash
```

Abra `https://<jumpserver-host>/` en el navegador y sustituya `<jumpserver-host>` por la dirección IP o el nombre de dominio del host donde se ejecuta JumpServer.

- Usuario: `admin`
- Contraseña: `ChangeMe`

## Capturas de pantalla

<table>
  <tr>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-01.png" alt="Panel" width="100%" /><br />Panel</td>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-02.png" alt="Gestión de activos" width="100%" /><br />Gestión de activos</td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-05.png" alt="Asistente de IA" width="100%" /><br />Asistente de IA</td>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-06.png" alt="Escritorio remoto (RDP)" width="100%" /><br />Escritorio remoto (RDP)</td>
  </tr>
</table>

<details>
<summary><b>Más capturas de pantalla</b></summary>
<br />

<table>
  <tr>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-03.png" alt="Conexión SSH" width="100%" /><br />Conexión SSH</td>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-04.png" alt="Consulta a la IA desde el terminal" width="100%" /><br />Consulta a la IA desde el terminal</td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-07.png" alt="Explorador de activos de KoKo TUI" width="100%" /><br />Explorador de activos de KoKo TUI</td>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-08.png" alt="Gestor de sesiones de KoKo TUI" width="100%" /><br />Gestor de sesiones de KoKo TUI</td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-09.png" alt="Pantalla de inicio clásica de KoKo" width="100%" /><br />Pantalla de inicio clásica de KoKo</td>
    <td width="50%" align="center" valign="top"><img src="assets/screenshot-10.png" alt="Lista de activos clásica de KoKo" width="100%" /><br />Lista de activos clásica de KoKo</td>
  </tr>
</table>

</details>

## Componentes

Los componentes de JumpServer se organizan según su función. Los proyectos principales proporcionan la plataforma, la interfaz web, la terminal, las conexiones de protocolo y las funciones de IA. Los componentes empresariales amplían el acceso a aplicaciones y protocolos. Los servicios auxiliares gestionan las grabaciones de sesiones y las operaciones de los hosts, mientras que las herramientas de despliegue facilitan la instalación y la entrega web.

### Proyectos principales

<table width="100%">
  <thead>
    <tr>
      <th width="160" align="left">Proyecto</th>
      <th width="135" align="center"><div align="center">Versión</div></th>
      <th width="550" align="center"><div align="center">Descripción</div></th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/jumpserver">JumpServer</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/jumpserver/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/jumpserver?sort=semver&amp;filter=v5.*&amp;label=tag" alt="JumpServer versión" /></a></div></td>
      <td width="550" align="left">Plataforma de gestión de accesos privilegiados de código abierto</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/lina">Lina</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/lina/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/lina?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Lina versión" /></a></div></td>
      <td width="550" align="left">Interfaz web de JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/luna">Luna</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/luna/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/luna?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Luna versión" /></a></div></td>
      <td width="550" align="left">Terminal web y cliente nativo de JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/koko">KoKo</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/koko/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/koko?sort=semver&amp;filter=v5.*&amp;label=tag" alt="KoKo versión" /></a></div></td>
      <td width="550" align="left">Conector y proxy de protocolos de uso general de JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/chen">Chen</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/chen/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/chen?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Chen versión" /></a></div></td>
      <td width="550" align="left">Conector de bases de datos web de JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/kael">Kael</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/kael/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/kael?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Kael versión" /></a></div></td>
      <td width="550" align="left">Componente de IA de JumpServer</td>
    </tr>
  </tbody>
</table>

### Componentes empresariales

<table width="100%">
  <thead>
    <tr>
      <th width="160" align="left">Proyecto</th>
      <th width="135" align="center"><div align="center">Versión</div></th>
      <th width="550" align="center"><div align="center">Descripción</div></th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/tinker">Tinker</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Versión privada" /></div></td>
      <td width="550" align="left">Conector de aplicaciones Windows de JumpServer (gratuito en la edición Community)</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/Panda">Panda</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Versión privada" /></div></td>
      <td width="550" align="left">Conector de aplicaciones Linux de JumpServer Enterprise Edition</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/razor">Razor</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Versión privada" /></div></td>
      <td width="550" align="left">Proxy del protocolo RDP de JumpServer Enterprise Edition</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/magnus">Magnus</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Versión privada" /></div></td>
      <td width="550" align="left">Proxy de protocolos de bases de datos de JumpServer Enterprise Edition</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/nec">Nec</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Versión privada" /></div></td>
      <td width="550" align="left">Proxy del protocolo VNC de JumpServer Enterprise Edition</td>
    </tr>
  </tbody>
</table>

### Servicios auxiliares

<table width="100%">
  <thead>
    <tr>
      <th width="160" align="left">Proyecto</th>
      <th width="135" align="center"><div align="center">Versión</div></th>
      <th width="550" align="center"><div align="center">Descripción</div></th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/video-worker">Video&nbsp;Worker</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Versión privada" /></div></td>
      <td width="550" align="left">Servicio de transcodificación de grabaciones de sesiones de JumpServer Enterprise Edition</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/jdmc">JDMC</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Versión privada" /></div></td>
      <td width="550" align="left">Servicio de operaciones y administración de hosts de JumpServer Enterprise Edition</td>
    </tr>
  </tbody>
</table>

### Despliegue y herramientas

<table width="100%">
  <thead>
    <tr>
      <th width="160" align="left">Proyecto</th>
      <th width="135" align="center"><div align="center">Versión</div></th>
      <th width="550" align="center"><div align="center">Descripción</div></th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/installer">Installer</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/installer/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/installer?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Installer versión" /></a></div></td>
      <td width="550" align="left">Herramienta de instalación y administración de JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/docker-web">Docker&nbsp;Web</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/docker-web/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/docker-web?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Docker Web versión" /></a></div></td>
      <td width="550" align="left">Puerta de enlace web y recursos estáticos de JumpServer</td>
    </tr>
  </tbody>
</table>

## Contribuir

Se agradecen las contribuciones. Consulte [CONTRIBUTING.md][contributing-link] para conocer las directrices.

## Licencia

Copyright (c) 2014-2026 FIT2CLOUD. Todos los derechos reservados.

Este proyecto se distribuye bajo la Licencia Pública General de GNU, versión 3 (GPLv3, la «Licencia»). Solo puede utilizar este archivo de conformidad con la Licencia. Puede obtener una copia en

https://www.gnu.org/licenses/gpl-3.0.html

Salvo que lo exija la ley aplicable o se acuerde por escrito, el software distribuido bajo la Licencia se proporciona «TAL CUAL», SIN GARANTÍAS NI CONDICIONES DE NINGÚN TIPO, expresas o implícitas. Consulte la Licencia para conocer los permisos y las limitaciones específicos.

<!-- JumpServer official link -->
[docs-link]: https://jumpserver.com/docs
[discord-link]: https://discord.com/invite/W6vYXmAQG2
[deepwiki-link]: https://deepwiki.com/jumpserver/jumpserver/
[contributing-link]: https://github.com/jumpserver/jumpserver/blob/dev/CONTRIBUTING.md

<!-- JumpServer Other link-->
[license-link]: https://www.gnu.org/licenses/gpl-3.0.html
[docker-link]: https://hub.docker.com/u/jumpserver
[github-release-link]: https://github.com/jumpserver/jumpserver/releases/latest
[github-stars-link]: https://github.com/jumpserver/jumpserver
[github-issues-link]: https://github.com/jumpserver/jumpserver/issues

<!-- Shield link-->
[docs-shield]: https://img.shields.io/badge/documentation-148F76
[github-release-shield]: https://img.shields.io/github/v/release/jumpserver/jumpserver
[github-stars-shield]: https://img.shields.io/github/stars/jumpserver/jumpserver?color=%231890FF&style=flat-square   
[docker-shield]: https://img.shields.io/docker/pulls/jumpserver/jms_all.svg
[license-shield]: https://img.shields.io/github/license/jumpserver/jumpserver
[deepwiki-shield]: https://img.shields.io/badge/deepwiki-devin?color=blue
[discord-shield]: https://img.shields.io/discord/1194233267294052363?style=flat&logo=discord&logoColor=%23f5f5f5&labelColor=%235462eb&color=%235462eb
