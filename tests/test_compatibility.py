"""Device compatibility tests with deterministic SDK replies and temporary ledgers."""
import ctypes as c
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import Workbook

from app import dahua_sdk as dh, hcnetsdk as hk
from app.device_import import ImportFormatError, read_devices


START = datetime(2026, 12, 31, 8, 10, 5)
END = START + timedelta(minutes=20)


class CompatibilityTests(unittest.TestCase):
    def test_win64_abi(self):
        self.assertEqual(c.sizeof(hk.NET_DVR_DIGITAL_CHANNEL_STATE), 580)
        self.assertEqual(c.sizeof(hk.NET_DVR_FILECOND), 96)
        self.assertEqual(c.sizeof(hk.NET_DVR_FINDDATA_V30), 188)
        self.assertEqual(c.sizeof(dh._PlaybackIn), 1120)
        self.assertEqual(c.sizeof(dh._PlaybackOut), 1024)
        self.assertEqual(dh._PlaybackIn.hwnd.offset, 48)
        self.assertEqual(dh._PlaybackIn.progress.offset, 56)

    def test_cvr_sparse_groups_and_partial_failure(self):
        sdk, dll = hk.HikSDK(), Mock()
        failed = set()
        pages = []
        def config(user, command, page, ptr, size, returned):
            data = ptr._obj
            if command == hk.NET_DVR_GET_DIGITAL_CHANNEL_STATE:
                data.byDigitalChanStateEx[0] = 10
                data.byDigitalChanStateEx[128] = 1
                return True
            pages.append(page)
            if page in failed:
                return False
            data.dwGroupNum = 4
            data.dwDChanNum = 256
            data.dwStartDChan = 33 + page * 64
            data.byAnalogChanEnable[0] = 1
            slot = data.struStreamMode[0].uGetStream.struChanInfo
            slot.byIPID = 1
            slot.byEnable = int(page != 3 and not failed)
            return True
        dll.NET_DVR_GetDVRConfig.side_effect = config
        with patch.object(sdk, "_require_dll", return_value=dll):
            def scan(previous=None):
                return sdk.enumerate_channels(7, 1, 1, 32, 33, previous=previous, retry_names=False)
            first = scan()
            self.assertEqual(pages, [0, 1, 2, 3])
            self.assertEqual([ch.channel_no for ch in first], [1, 33, 97, 161, 225])
            self.assertEqual([ch.online for ch in first], [True, True, False, True, True])
            first[2].name = "仓库"
            failed.add(1)
            updated = scan(first)
            self.assertEqual([ch.online for ch in updated], [True, False, False, False, True])
            self.assertEqual(updated[2].name, "仓库")
            failed.add(0)
            self.assertEqual([ch.channel_no for ch in scan(updated)], [1, 33, 97, 161, 225])

    def test_cvr_group_hint_without_total_and_invalid_hints(self):
        sdk, dll = hk.HikSDK(), Mock()
        def config(user, command, page, ptr, size, returned):
            if command == hk.NET_DVR_GET_DIGITAL_CHANNEL_STATE:
                return False
            data = ptr._obj
            data.dwGroupNum = 2 if user == 1 else 0xffffffff
            data.dwDChanNum = 0 if user == 1 else 0xffffffff
            data.dwStartDChan = 1
            slot = data.struStreamMode[63]
            slot.byGetStreamType = 6
            slot.uGetStream.struIPChan.wIPID = 3
            return True
        dll.NET_DVR_GetDVRConfig.side_effect = config
        with patch.object(sdk, "_require_dll", return_value=dll):
            for user, count, expected in [(1, 0, [64, 128]), (1, 64, [64, 128]), (2, 64, [64])]:
                channels = sdk.enumerate_channels(user, 0, 1, count, 1, retry_names=False)
                self.assertEqual([ch.channel_no for ch in channels], expected)
                self.assertFalse(any(ch.online for ch in channels))

    def test_hik_search_fallback_closes_both_handles_and_forgets_on_logout(self):
        sdk = hk.HikSDK()
        dll = sdk._dll = Mock()
        dll.NET_DVR_FindFile_V40.return_value = 0
        dll.NET_DVR_FindNextFile_V40.return_value = 1004
        dll.NET_DVR_GetLastError.return_value = 23
        dll.NET_DVR_FindFile_V30.return_value = 11
        def advance(handle, ptr):
            row = ptr._obj
            if row.dwFileSize:
                return hk.NET_DVR_NOMOREFILE
            row.struStartTime = hk.NET_DVR_TIME.from_datetime(START)
            row.struStopTime = hk.NET_DVR_TIME.from_datetime(END)
            row.dwFileSize = 32
            row.byLocked = 1
            row.byFileType = 2
            return hk.NET_DVR_FILE_SUCCESS
        dll.NET_DVR_FindNextFile_V30.side_effect = advance
        with patch.object(sdk, "_require_dll", return_value=dll):
            for _ in range(2):
                record, = sdk.find_recordings(9, 99, START, END)
                self.assertEqual((record.start_time, record.stop_time, record.file_type, record.locked),
                                 (START, END, 2, True))
            self.assertEqual(dll.NET_DVR_FindFile_V30.call_args.args[1]._obj.lChannel, 99)
            self.assertEqual(dll.NET_DVR_FindFile_V40.call_count, 1)
            self.assertEqual([x.args[0] for x in dll.NET_DVR_FindClose_V30.call_args_list], [0, 11, 11])
            sdk.logout(9)
            sdk.find_recordings(9, 99, START, END)
            self.assertEqual(dll.NET_DVR_FindFile_V40.call_count, 2)

    def test_hik_empty_denied_timeout_or_cancel_do_not_retry(self):
        sdk, dll = hk.HikSDK(), Mock()
        with patch.object(sdk, "_require_dll", return_value=dll):
            dll.NET_DVR_FindFile_V40.return_value = 3
            dll.NET_DVR_FindNextFile_V40.return_value = hk.NET_DVR_FILE_NOFIND
            self.assertEqual(sdk.find_recordings(1, 33, START, END), [])
            dll.NET_DVR_FindFile_V40.return_value = -1
            for code in (2, 10, 13, 17):
                dll.NET_DVR_GetLastError.return_value = code
                with self.assertRaises(hk.HikSDKError) as caught:
                    sdk.find_recordings(1, 33, START, END)
                self.assertEqual(caught.exception.error_code, code)
            dll.NET_DVR_GetLastError.return_value = 23
            self.assertEqual(sdk.find_recordings(1, 33, START, END, cancelled=Mock(side_effect=[False, True])), [])
            dll.NET_DVR_FindFile_V30.assert_not_called()

    def test_dahua_ex2_preserves_pointer_progress_seek_and_stop(self):
        sdk = dh.DahuaSDK()
        dll = sdk._dll = Mock()
        dll.CLIENT_PlayBackByTimeEx.return_value = 0
        dll.CLIENT_GetLastError.return_value = 0x80000017
        hwnd, handle = 2**34 + 5, 2**36 + 8
        def open_ex2(login, channel, ptr, out):
            request = ptr._obj
            self.assertEqual((login, channel, request.hwnd), (9, 0, hwnd))
            self.assertEqual((request.start.decode(), request.end.decode()), (START, END))
            request.progress(handle, 100, 41, request.progress_user)
            return handle
        dll.CLIENT_PlayBackByTimeEx2.side_effect = open_ex2
        for _ in range(2):
            self.assertEqual(sdk.start_playback_by_time(9, 0, START, END, hwnd), handle)
            self.assertEqual(sdk.playback_progress(handle), 41)
            sdk.playback_seek_time(handle, START + timedelta(seconds=4))
            dll.CLIENT_SeekPlayBack.assert_called_with(handle, 4, 0xffffffff)
            dll.CLIENT_StopPlayBack.side_effect = [False, True]
            with self.assertRaises(dh.DahuaSDKError):
                sdk.stop_playback(handle)
            self.assertIn(("play", handle), sdk._callbacks)
            sdk.stop_playback(handle)
            self.assertNotIn(("play", handle), sdk._callbacks)
        dll.CLIENT_PlayBackByTimeEx.assert_called_once()
        sdk.logout(9)
        self.assertFalse(sdk._prefer_ex2)

    def test_download_late_callback_cannot_finish_reused_handle(self):
        sdk = dh.DahuaSDK()
        sdk._dll = dll = Mock()
        dll.CLIENT_DownloadByTimeEx.return_value = 42
        dll.CLIENT_StopDownload.return_value = 1
        def begin():
            sdk.start_download_by_time(1, 0, START, END, Path("sample.mp4"))
            return dll.CLIENT_DownloadByTimeEx.call_args.args[6:8]

        old, stale = begin()
        sdk.stop_download(42)
        current, token = begin()
        done = sdk.download_completion(42)
        self.assertIs(old, current)
        self.assertNotEqual(stale, token)
        current(42, 100, 23, 0, dh._Record(), token)
        old(42, 100, 0xffffffff, 0, dh._Record(), stale)
        self.assertEqual(sdk.get_download_pos(42), 23)
        self.assertFalse(done.is_set())
        current(42, 100, 0xfffffffe, 0, dh._Record(), token)
        current(42, 100, 0xffffffff, 0, dh._Record(), token)
        self.assertEqual(sdk.get_download_pos(42), 200)
        self.assertTrue(done.is_set())
        sdk.stop_download(42)
        self.assertFalse(sdk._states)

    def test_missing_entry_points_use_only_complete_interfaces(self):
        hik, dll = hk.HikSDK(), Mock()
        dll.NET_DVR_FindNextFile_V40 = None
        dll.NET_DVR_FindFile_V30.return_value = 45
        dll.NET_DVR_FindNextFile_V30.return_value = hk.NET_DVR_FILE_NOFIND
        with patch.object(hik, "_require_dll", return_value=dll):
            self.assertEqual(hik.find_recordings(1, 33, START, END), [])
            dll.NET_DVR_FindFile_V40.assert_not_called()
            dll.NET_DVR_FindClose_V30.assert_called_once_with(45)
            dll.NET_DVR_FindFile_V30 = None
            with self.assertRaises(hk.HikSDKError):
                hik.find_recordings(1, 33, START, END)
        sdk = dh.DahuaSDK()
        sdk._dll = Mock()
        sdk._dll.CLIENT_PlayBackByTimeEx = None
        sdk._dll.CLIENT_PlayBackByTimeEx2.return_value = 52
        self.assertEqual(sdk.start_playback_by_time(1, 0, START, END, 12), 52)
        sdk.stop_playback(52)
        sdk._dll.CLIENT_PlayBackByTimeEx2 = None
        with self.assertRaises(dh.DahuaSDKError):
            sdk.start_playback_by_time(1, 0, START, END, 12)

    def test_dahua_permission_busy_and_timeout_never_switch_interface(self):
        sdk = dh.DahuaSDK()
        dll = sdk._dll = Mock()
        dll.CLIENT_PlayBackByTimeEx.return_value = 0
        for code in (25, 1033, 107):
            dll.CLIENT_GetLastError.return_value = code | 0x80000000
            with self.assertRaises(dh.DahuaSDKError) as caught:
                sdk.start_playback_by_time(1, 7, START, END, 1)
            self.assertEqual(caught.exception.error_code, code)
        dll.CLIENT_PlayBackByTimeEx2.assert_not_called()
        self.assertFalse(sdk._callbacks)

    def test_alias_csv_and_ambiguous_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "list.csv"
            path.write_text("User_Name,IP Address,Vendor,Device Name*,PWD,RTSP Port,Enabled\n"
                            "viewer,cam.local,DaHua,Gate, 001 ,554,no\n", encoding="utf-8-sig")
            dev = read_devices(path, [], "Group")[0].device
            self.assertEqual((dev.username, dev.name, dev.password, dev.port, dev.enabled),
                             ("viewer", "Gate", " 001 ", 37777, False))
            for header in ("IP,地址,品牌", "IP,设备名称", "IP,品牌,password,密码", "IP,品牌,secret"):
                path.write_text(header + "\n", encoding="utf8")
                with self.assertRaises(ImportFormatError) as caught:
                    read_devices(path, [], "Group")
                self.assertNotIn("secret", str(caught.exception))

    def test_excel_moved_stream_key_and_single_sheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "list.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["验证码", "设备IP*", "协议类型", "通道号(选填)", "登录账号*", "管理端口"])
            for key in ("AbC123", 123456, "=1+2"):
                sheet.append([key, "nvr.local", "海康", 33, "viewer", 8001])
            book.save(path)
            rows = read_devices(path, [], "Group", "common")
            dev = rows[0].device
            self.assertEqual((dev.stream_key, dev.port, dev.password), ("AbC123", 8001, "common"))
            self.assertTrue(all(row.error for row in rows[1:]))
            book.create_sheet("other")
            book.save(path)
            book.close()
            with self.assertRaises(ImportFormatError):
                read_devices(path, [], "Group", "common")
