"""Read and update the workbench's local configuration without exposing secrets."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

import yaml


DEFAULT_STORE_NAME = "CH亚马逊-杭杭"
ACCOUNT_SECTIONS = {
    "lingxing": ("username", "password"),
    "kjtong": ("username", "password"),
}
ZINIAO_BROWSER_FIELDS = ("client_path", "webdriver_path", "socket_port", "version")
ZINIAO_USER_FIELDS = ("company", "username", "password")


def read_config(path):
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        return {}, "absent"
    try:
        data = yaml.safe_load(contents.decode("utf-8-sig"))
    except (UnicodeError, yaml.YAMLError):
        raise ValueError("config.yaml 格式有误，请检查 UTF-8 编码和 YAML 缩进。") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("config.yaml 顶层必须是按名称分组的配置。")
    return data, hashlib.sha256(contents).hexdigest()


def section(data, key, *, create=False):
    value = data.get(key)
    if value is None:
        value = {}
        if create:
            data[key] = value
    if not isinstance(value, dict):
        raise ValueError(f"config.yaml 的 {key} 必须是按名称分组的配置。")
    return value


def ziniao_section(data, *, create=False):
    if "ziniao" not in data and ("browser" in data or "user_info" in data):
        return data
    return section(data, "ziniao", create=create)


def has_value(value):
    text = str(value or "").strip()
    return bool(text and not text.startswith("YOUR_"))


def public_fields(data, fields):
    public = {}
    for field in fields:
        raw = data.get(field)
        value = str(raw) if type(raw) in (str, int) else ""
        if field == "password":
            public[f"has_{field}"] = has_value(value)
        elif field == "socket_port":
            public[field] = value or "16851"
        elif field == "version":
            public[field] = value or "v6"
        else:
            public[field] = value
    return public


def config_summary(root, path, data, revision):
    ziniao = ziniao_section(data)
    browser = section(ziniao, "browser")
    user = section(ziniao, "user_info")
    fields = {
        **public_fields(browser, ZINIAO_BROWSER_FIELDS),
        **public_fields(user, ZINIAO_USER_FIELDS),
        **public_fields(ziniao, ("store_name",)),
    }
    missing = [
        label
        for key, label in (("company", "企业"), ("username", "账号"))
        if not has_value(fields[key])
    ]
    if not fields["has_password"]:
        missing.append("密码")
    if not fields["client_path"] or not (root / fields["client_path"]).is_file():
        missing.append("有效的客户端路径")
    port = fields["socket_port"]
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        missing.append("有效的服务端口")
    if fields["version"] not in {"v5", "v6"}:
        missing.append("受支持的客户端版本")
    store = (
        os.getenv("ZINIAO_STORE_NAME", "").strip()
        or fields["store_name"].strip()
        or DEFAULT_STORE_NAME
    )
    return {
        "ok": True,
        "config_path": str(path),
        "exists": revision != "absent",
        "revision": revision,
        "accounts": {
            "ziniao": fields,
            **{
                key: public_fields(section(data, key), account_fields)
                for key, account_fields in ACCOUNT_SECTIONS.items()
            },
        },
        "effective_store_name": store,
        "ziniao_ready": not missing,
        "ziniao_missing": missing,
    }


def field_updates(supplied, fields):
    updates = {}
    for field in fields:
        value = supplied.get(field)
        if value is None or value == "":
            continue
        if field == "socket_port" and type(value) is int:
            value = str(value)
        if not isinstance(value, str):
            raise ValueError("设置字段类型有误，请检查输入。")
        if not value.strip():
            continue
        value = value if field == "password" else value.strip()
        if field == "socket_port":
            if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
                raise ValueError("紫鸟服务端口须为 1 至 65535 的整数。")
            value = int(value)
        elif field == "version" and value not in {"v5", "v6"}:
            raise ValueError("紫鸟客户端版本须为 v5 或 v6。")
        elif field == "store_name" and (
            value in {".", ".."} or any(character in value for character in "\\/:*?\"<>|\r\n")
        ):
            raise ValueError("紫鸟店铺名称不能包含路径字符或换行。")
        updates[field] = value
    return updates


def update_config(data, accounts):
    incoming = section(accounts, "ziniao")
    browser = field_updates(incoming, ZINIAO_BROWSER_FIELDS)
    user = field_updates(incoming, ZINIAO_USER_FIELDS)
    store = field_updates(incoming, ("store_name",))
    if browser or user or store:
        ziniao = ziniao_section(data, create=True)
        if browser:
            section(ziniao, "browser", create=True).update(browser)
        if user:
            section(ziniao, "user_info", create=True).update(user)
        ziniao.update(store)
    for key, fields in ACCOUNT_SECTIONS.items():
        updates = field_updates(section(accounts, key), fields)
        if updates:
            section(data, key, create=True).update(updates)


def save_config(path, data, previous_revision):
    contents = yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8")
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".workbench-config-", suffix=".tmp", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(contents)
        if read_config(path)[1] != previous_revision:
            raise ValueError("配置文件已在其他窗口更新，请重新读取后保存。")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return hashlib.sha256(contents).hexdigest()


def execute(action, request):
    if not isinstance(request, dict) or not isinstance(request.get("root"), str) or not request["root"].strip():
        raise ValueError("请选择发货项目目录。")
    root = Path(request["root"]).resolve()
    if not root.is_dir():
        raise ValueError("发货项目目录不存在，请在工作环境重新选择。")
    path = root / "config.yaml"
    data, revision = read_config(path)
    if action == "save":
        expected = request.get("revision")
        if expected is not None and expected != revision:
            raise ValueError("配置文件已在其他窗口更新，请重新读取后保存。")
        update_config(data, section(request, "accounts"))
        config_summary(root, path, data, revision)
        revision = save_config(path, data, revision)
    return config_summary(root, path, data, revision)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "save"))
    parser.add_argument("--request", required=True, help="UTF-8 JSON file, or - to read stdin")
    options = parser.parse_args()
    try:
        if options.request == "-":
            text = sys.stdin.buffer.read().decode("utf-8-sig")
        else:
            text = Path(options.request).read_text(encoding="utf-8-sig")
        result = execute(options.action, json.loads(text))
    except (UnicodeError, json.JSONDecodeError):
        result = {"ok": False, "error": "工作台设置请求格式有误。"}
    except ValueError as error:
        result = {"ok": False, "error": str(error)}
    except (OSError, yaml.YAMLError):
        result = {"ok": False, "error": "无法读取或写入 config.yaml，请检查目录权限及文件占用。"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
