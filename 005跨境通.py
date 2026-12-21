"""按 002 的报关分组分别办理跨境通货件，共用 003 的 SKU 上传表。"""

from shipment_handoff import main


if __name__ == "__main__":
    try:
        main(cross_border_only=True)
    except (ValueError, OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
