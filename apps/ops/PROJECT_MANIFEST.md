# 项目配置文件

在仓库根目录添加 `.jumpserver/manifest.json`，使用 UTF-8 编码。文件可选，大小上限为 256 KiB。脚本和 Playbook 共用同一种格式。

## 脚本示例

将下列文件与仓库根目录下的 `deploy.sh` 一起提交。

```json
{
  "version": 1,
  "name": "应用部署",
  "description": "向指定环境部署应用",
  "kind": "script",
  "entry": "deploy.sh",
  "parameters": [
    { "name": "VERSION", "label": "版本号", "type": "text", "required": true },
    { "name": "ENV", "label": "环境", "type": "select", "options": ["dev", "test", "prod"], "default": "test" },
    { "name": "HTTP_PROXY", "label": "代理地址", "usage": "environment" },
    { "name": "REGISTRY", "label": "镜像仓库", "usage": "credential", "credential_kind": "username_password", "required": true }
  ]
}
```

在作业中绑定镜像仓库凭据，设置版本号和代理地址。脚本中的普通参数可以写作 `{{ VERSION }}`，远端 Shell 可以通过 `$HTTP_PROXY` 读取环境变量。

## Playbook 示例

```json
{
  "version": 1,
  "kind": "playbook",
  "entry": "site.yml",
  "parameters": [
    { "name": "REGION", "label": "区域", "required": true }
  ]
}
```

将 `site.yml` 放在仓库根目录，在 Playbook 中用 `{{ jms_REGION }}` 引用参数。

## 字段

- `version` 必填，当前为数字 `1`。`kind` 必填，可取 `script` 或 `playbook`。
- `entry` 为相对路径。脚本支持子目录中的 .sh、.bash、.py、.ps1 文件。Playbook 使用根目录下的 .yml 或 .yaml 文件。省略时应有可识别的默认入口，例如 `main.sh`、`main.yml` 或唯一的入口。作业可以选择其他入口。
- `name` 和 `description` 可选，在 Git 仓库详情中展示。工作空间的项目名由用户确定，方便同一仓库按分支建立多个项目。
- `parameters` 是有序数组，省略时表示没有声明参数。每个参数需要唯一的 `name`，可选 `label`、`description`、`group`、`required` 和 `default`。`required` 默认为 `false`。
- `type` 默认为 `text`，还支持 `textarea`、`number`、`bool`、`select`、`multi_select`、`secret`。选择类型需要 `options` 字符串数组，选项可以写成 `显示名称:值`。多选默认值使用数组。
- `usage` 默认为 `parameter`。环境变量使用 `environment`，凭据使用 `credential` 并指定 `credential_kind`，二者均使用 `text` 类型。凭据类型可用 `username_password`、`ssh_key`、`git`、`http_token`、`vault`、`generic`。
- 密文参数和凭据禁止设置默认值。凭据由作业绑定，仓库中不要存放口令、令牌、私钥或凭据 ID。

## 同步与导入

Git 同步会同时发布仓库文件、入口和参数。清单生效时，入口和参数在界面只读。已发布项目不能切换类型。固定版本的作业继续使用指定版本的声明。文件格式、入口或参数校验失败时，保留上次成功版本。

仓库没有配置文件时可以手工设置类型、入口和参数。首次自动识别时优先使用 Playbook，再检查脚本。移除配置文件后恢复本地手工参数，入口重新自动识别。

ZIP 导入时将脚本或 Playbook 和可选的 `.jumpserver/` 目录直接放在压缩包根目录。导入只读取一次配置文件，生成可编辑的内置项目。之后请在项目界面修改参数和入口。
