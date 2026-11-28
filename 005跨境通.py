"""在 IDE 直接运行，按本票 002 报关项号合并、排序、保存并回读跨境通货件。"""

from shipment_handoff import main


if __name__ == "__main__":
    try:
        main(cross_border_only=True)
    except (ValueError, OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
