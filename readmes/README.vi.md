<div align="center">
  <a name="readme-top"></a>
  <a href="https://jumpserver.com" target="_blank"><img src="assets/jumpserver-logo.svg" alt="JumpServer" width="300" /></a>
  
## Nền tảng PAM mã nguồn mở (máy chủ bastion)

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

## JumpServer là gì?

JumpServer là nền tảng quản lý truy cập đặc quyền (PAM) mã nguồn mở có tích hợp AI. Nền tảng cung cấp cho các nhóm DevOps và CNTT một không gian làm việc thống nhất để truy cập an toàn vào SSH, RDP, Kubernetes, cơ sở dữ liệu, trang web, RemoteApp, VirtualApp và nhiều tài nguyên khác.

Bạn có thể triển khai JumpServer trên hạ tầng riêng và vận hành mà không cần kết nối Internet. Theo mặc định, sau mỗi lần cài đặt trực tuyến thành công, trình cài đặt gửi một yêu cầu để [thống kê số lượt cài đặt theo phiên bản](../SECURITY.md#self-hosting-and-installation-statistics). Bạn có thể tắt tính năng này.

<img alt="Sơ đồ kiến trúc JumpServer" src="assets/jumpserver-architecture.gif" />

## Bắt đầu nhanh

Chuẩn bị một máy chủ Linux 64 bit mới, có ít nhất 4 nhân CPU và 8 GB RAM.

```sh
curl -sSL https://github.com/jumpserver/jumpserver/releases/latest/download/quick_start.sh | bash
```

Mở `https://<jumpserver-host>/` trong trình duyệt và thay `<jumpserver-host>` bằng địa chỉ IP hoặc tên miền của máy chủ đang chạy JumpServer.

- Tên đăng nhập: `admin`
- Mật khẩu: `ChangeMe`

## Ảnh chụp màn hình

<p align="center">
  <img src="assets/screenshot-01.png" alt="Bảng điều khiển PAM của JumpServer" title="Bảng điều khiển PAM của JumpServer" width="49%" />
  <img src="assets/screenshot-02.png" alt="Quản lý tài sản trong JumpServer" title="Quản lý tài sản trong JumpServer" width="49%" />
</p>

<p align="center">
  <img src="assets/screenshot-03.png" alt="Hộp thoại kết nối SSH của JumpServer" title="Hộp thoại kết nối SSH của JumpServer" width="49%" />
  <img src="assets/screenshot-04.png" alt="Yêu cầu AI từ terminal JumpServer" title="Yêu cầu AI từ terminal JumpServer" width="49%" />
</p>

<p align="center">
  <img src="assets/screenshot-05.png" alt="Trợ lý AI của JumpServer" title="Trợ lý AI của JumpServer" width="49%" />
  <img src="assets/screenshot-06.png" alt="Phiên máy tính từ xa trong JumpServer" title="Phiên máy tính từ xa trong JumpServer" width="49%" />
</p>

<p align="center">
  <img src="assets/screenshot-07.png" alt="KoKo TUI asset browser with searchable authorized assets" title="KoKo TUI asset browser with searchable authorized assets" width="49%" />
  <img src="assets/screenshot-08.png" alt="KoKo TUI multi-session manager for switching between active SSH sessions" title="KoKo TUI multi-session manager for switching between active SSH sessions" width="49%" />
</p>

<p align="center">
  <img src="assets/screenshot-09.png" alt="KoKo classic text-mode home screen with connection shortcuts" title="KoKo classic text-mode home screen with connection shortcuts" width="49%" />
  <img src="assets/screenshot-10.png" alt="KoKo classic text-mode asset list with authorized SSH targets" title="KoKo classic text-mode asset list with authorized SSH targets" width="49%" />
</p>

## Thành phần

Các thành phần của JumpServer được nhóm theo vai trò. Các dự án cốt lõi cung cấp nền tảng, giao diện web, terminal, kết nối giao thức và khả năng AI. Các thành phần dành cho doanh nghiệp mở rộng quyền truy cập vào ứng dụng và giao thức. Các dịch vụ hỗ trợ xử lý bản ghi phiên làm việc và vận hành máy chủ, còn các công cụ triển khai giúp đơn giản hóa việc cài đặt và phân phối nội dung web.

### Dự án cốt lõi

<table width="100%">
  <thead>
    <tr>
      <th width="160" align="left">Dự án</th>
      <th width="135" align="center"><div align="center">Phiên bản</div></th>
      <th width="550" align="center"><div align="center">Mô tả</div></th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/jumpserver">JumpServer</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/jumpserver/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/jumpserver?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Phiên bản JumpServer" /></a></div></td>
      <td width="550" align="left">Nền tảng quản lý truy cập đặc quyền mã nguồn mở</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/lina">Lina</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/lina/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/lina?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Phiên bản Lina" /></a></div></td>
      <td width="550" align="left">Giao diện web của JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/luna">Luna</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/luna/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/luna?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Phiên bản Luna" /></a></div></td>
      <td width="550" align="left">Terminal web và ứng dụng khách gốc của JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/koko">KoKo</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/koko/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/koko?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Phiên bản KoKo" /></a></div></td>
      <td width="550" align="left">Bộ kết nối và proxy giao thức đa dụng của JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/chen">Chen</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/chen/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/chen?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Phiên bản Chen" /></a></div></td>
      <td width="550" align="left">Bộ kết nối cơ sở dữ liệu trên web của JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/kael">Kael</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/kael/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/kael?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Phiên bản Kael" /></a></div></td>
      <td width="550" align="left">Thành phần AI của JumpServer</td>
    </tr>
  </tbody>
</table>

### Thành phần doanh nghiệp

<table width="100%">
  <thead>
    <tr>
      <th width="160" align="left">Dự án</th>
      <th width="135" align="center"><div align="center">Phiên bản</div></th>
      <th width="550" align="center"><div align="center">Mô tả</div></th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/tinker">Tinker</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Phiên bản riêng tư" /></div></td>
      <td width="550" align="left">Bộ kết nối ứng dụng Windows của JumpServer (miễn phí cho phiên bản Cộng đồng)</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/Panda">Panda</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Phiên bản riêng tư" /></div></td>
      <td width="550" align="left">Bộ kết nối ứng dụng Linux của JumpServer Enterprise Edition</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/razor">Razor</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Phiên bản riêng tư" /></div></td>
      <td width="550" align="left">Proxy giao thức RDP của JumpServer Enterprise Edition</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/magnus">Magnus</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Phiên bản riêng tư" /></div></td>
      <td width="550" align="left">Proxy giao thức cơ sở dữ liệu của JumpServer Enterprise Edition</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/nec">Nec</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Phiên bản riêng tư" /></div></td>
      <td width="550" align="left">Proxy giao thức VNC của JumpServer Enterprise Edition</td>
    </tr>
  </tbody>
</table>

### Dịch vụ hỗ trợ

<table width="100%">
  <thead>
    <tr>
      <th width="160" align="left">Dự án</th>
      <th width="135" align="center"><div align="center">Phiên bản</div></th>
      <th width="550" align="center"><div align="center">Mô tả</div></th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/video-worker">Video&nbsp;Worker</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Phiên bản riêng tư" /></div></td>
      <td width="550" align="left">Dịch vụ chuyển mã bản ghi phiên làm việc của JumpServer Enterprise Edition</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/jdmc">JDMC</a></td>
      <td width="135" align="center"><div align="center"><img src="https://img.shields.io/badge/tag-private-red" alt="Phiên bản riêng tư" /></div></td>
      <td width="550" align="left">Dịch vụ vận hành và quản lý máy chủ của JumpServer Enterprise Edition</td>
    </tr>
  </tbody>
</table>

### Triển khai và công cụ

<table width="100%">
  <thead>
    <tr>
      <th width="160" align="left">Dự án</th>
      <th width="135" align="center"><div align="center">Phiên bản</div></th>
      <th width="550" align="center"><div align="center">Mô tả</div></th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/installer">Installer</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/installer/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/installer?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Phiên bản Installer" /></a></div></td>
      <td width="550" align="left">Công cụ cài đặt và quản lý JumpServer</td>
    </tr>
    <tr>
      <td width="160" align="left" nowrap><a href="https://github.com/jumpserver/docker-web">Docker&nbsp;Web</a></td>
      <td width="135" align="center"><div align="center"><a href="https://github.com/jumpserver/docker-web/tags"><img src="https://img.shields.io/github/v/tag/jumpserver/docker-web?sort=semver&amp;filter=v5.*&amp;label=tag" alt="Phiên bản Docker Web" /></a></div></td>
      <td width="550" align="left">Cổng web và tài nguyên tĩnh của JumpServer</td>
    </tr>
  </tbody>
</table>

## Đóng góp

Chúng tôi hoan nghênh mọi đóng góp. Xem [CONTRIBUTING.md][contributing-link] để biết hướng dẫn.

## Giấy phép

Bản quyền (c) 2014-2026 FIT2CLOUD. Bảo lưu mọi quyền.

Dự án được cấp phép theo Giấy phép Công cộng GNU phiên bản 3 (GPLv3, sau đây gọi là "Giấy phép"); bạn chỉ được sử dụng tệp này khi tuân thủ Giấy phép. Bạn có thể xem bản sao của Giấy phép tại

https://www.gnu.org/licenses/gpl-3.0.html

Trừ khi pháp luật hiện hành yêu cầu hoặc có thỏa thuận bằng văn bản, phần mềm được phân phối theo Giấy phép được cung cấp "NGUYÊN TRẠNG", KHÔNG KÈM BẤT KỲ BẢO ĐẢM HAY ĐIỀU KIỆN NÀO, dù rõ ràng hay ngụ ý. Xem Giấy phép để biết các quy định cụ thể về quyền và giới hạn.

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
