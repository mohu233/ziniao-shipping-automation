"""同步已确认的 STA 批次并逐票下载领星装箱单。"""

from shipment_handoff import download_lingxing_main


if __name__ == "__main__":
    try:
        download_lingxing_main()
    except (ValueError, OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
