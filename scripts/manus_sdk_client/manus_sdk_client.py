#!/usr/bin/env python3
"""Manus SDK v3.1.1 纯 Python ctypes 客户端（无需编译 C++ 版本）。

与 C++ 版 ManusSdkClient.exe 功能等价：
- 连接 Manus Core（Local / Remote / Integrated）并订阅原始骨骼流，
  坐标系采用 Unity 兼容约定（LH、Y-up、Z-from-viewer、米制）
- 订阅 Manus Core TrackerStream，获取头部 / 左右手 Tracker 位姿
- 以 UDP JSON 推送骨骼与 Tracker 帧到 MANUS_OUT_PORT（默认 9001），
  与 backend/lib/manus-service.js 的输入格式完全一致
- 从 MANUS_TRACKER_IN_PORT（默认 9002）接收后端转发的 Vive Tracker
  位姿 JSON，再通过 CoreSdk_SendDataForTrackers 回灌给 Core，
  让 Manus Dashboard 校准的 tracker-to-wrist 偏移生效

与 C++ 版的差异：
- tracker 回灌使用的 userId 默认 0（或通过 MANUS_USER_ID 覆盖），
  不解析 Landscape 结构；单用户场景下通常不影响。

环境变量：
  MANUS_CONNECTION_MODE   local（默认） | remote | integrated
  MANUS_OUT_HOST          127.0.0.1
  MANUS_OUT_PORT          9001
  MANUS_TRACKER_IN_PORT   9002
  MANUS_SEND_RATE         60 (Hz)
  MANUS_TRACKER_FEED      1 回灌 Vive → Core（默认） | 0 关闭
  MANUS_USER_ID           0 回灌目标用户 ID
  MANUS_SDK_DLL           手动指定 DLL 路径
"""

import ctypes as C
import json
import os
import signal
import socket
import sys
import threading
import time
from ctypes import (
    CFUNCTYPE, POINTER, Structure, byref,
    c_bool, c_char, c_float, c_int32, c_uint32, c_uint64,
)


# ---------------------------------------------------------------------------
# Constants (mirror ManusSDKTypes.h #defines)
# ---------------------------------------------------------------------------
MAX_NUM_CHARS_IN_HOST_NAME = 256
MAX_NUM_CHARS_IN_IP_ADDRESS = 40
MAX_NUM_CHARS_IN_TRACKER_ID = 32
MAX_NUM_CHARS_IN_VERSION = 16


# ---------------------------------------------------------------------------
# Enum values (from ManusSDKTypes.h)
# ---------------------------------------------------------------------------
class SDKReturnCode:
    Success = 0
    NotConnected = 11


class Side:
    Invalid = 0
    Left = 1
    Right = 2
    Center = 3


class ChainType:
    _NAMES = {
        0: 'unknown', 1: 'arm', 2: 'leg', 3: 'neck', 4: 'spine',
        5: 'thumb', 6: 'index', 7: 'middle', 8: 'ring', 9: 'pinky',
        10: 'pelvis', 11: 'head', 12: 'shoulder', 13: 'hand',
        14: 'foot', 15: 'toe',
    }


class FingerJointType:
    _NAMES = {
        0: '', 1: 'metacarpal', 2: 'proximal',
        3: 'intermediate', 4: 'distal', 5: 'tip',
    }


class AxisPolarity:
    PositiveY = 5


class AxisView:
    ZFromViewer = 1


class HandMotion:
    Auto = 4


class TrackerType:
    Unknown = 0
    Head = 1
    Waist = 2
    LeftHand = 3
    RightHand = 4
    LeftFoot = 5
    RightFoot = 6


class TrackingQuality:
    Trackable = 2


SIDE_STR = {Side.Invalid: 'x', Side.Left: 'l', Side.Right: 'r', Side.Center: 'c'}
SIDE_HAND = {Side.Left: 'left', Side.Right: 'right'}

TRACKER_TYPE_NAMES = {
    TrackerType.Unknown: 'unknown',
    TrackerType.Head: 'head',
    TrackerType.Waist: 'waist',
    TrackerType.LeftHand: 'left_hand',
    TrackerType.RightHand: 'right_hand',
    TrackerType.LeftFoot: 'left_foot',
    TrackerType.RightFoot: 'right_foot',
}

TRACKER_TYPE_ROLES = {
    TrackerType.Head: 'head',
    TrackerType.LeftHand: 'left_wrist',
    TrackerType.RightHand: 'right_wrist',
    TrackerType.Waist: 'waist',
    TrackerType.LeftFoot: 'left_foot',
    TrackerType.RightFoot: 'right_foot',
}

TRACKING_QUALITY_NAMES = {
    0: 'untrackable',
    1: 'bad_tracking',
    2: 'trackable',
}


# ---------------------------------------------------------------------------
# Struct definitions (mirror ManusSDKTypes.h exactly — field order matters!)
# ---------------------------------------------------------------------------
class ManusVec3(Structure):
    _fields_ = [('x', c_float), ('y', c_float), ('z', c_float)]


class ManusQuaternion(Structure):
    # Note: w first (matches C header)
    _fields_ = [('w', c_float), ('x', c_float), ('y', c_float), ('z', c_float)]


class ManusTransform(Structure):
    _fields_ = [
        ('position', ManusVec3),
        ('rotation', ManusQuaternion),
        ('scale', ManusVec3),
    ]


class ManusTimestamp(Structure):
    _fields_ = [('time', c_uint64)]


class SkeletonNode(Structure):
    _fields_ = [
        ('id', c_uint32),
        ('transform', ManusTransform),
    ]


class NodeInfo(Structure):
    _fields_ = [
        ('nodeId', c_uint32),
        ('parentId', c_uint32),
        ('chainType', c_int32),
        ('side', c_int32),
        ('fingerJointType', c_int32),
    ]


class RawSkeletonInfo(Structure):
    _fields_ = [
        ('gloveId', c_uint32),
        ('nodesCount', c_uint32),
        ('publishTime', ManusTimestamp),
    ]


class SkeletonStreamInfo(Structure):
    _fields_ = [
        ('publishTime', ManusTimestamp),
        ('skeletonsCount', c_uint32),
    ]


class TrackerStreamInfo(Structure):
    _fields_ = [
        ('publishTime', ManusTimestamp),
        ('trackerCount', c_uint32),
    ]


class CoordinateSystemVUH(Structure):
    _fields_ = [
        ('view', c_int32),
        ('up', c_int32),
        ('handedness', c_int32),
        ('unitScale', c_float),
    ]


class Version(Structure):
    _fields_ = [
        ('major', c_uint32),
        ('minor', c_uint32),
        ('patch', c_uint32),
        ('label', c_char * MAX_NUM_CHARS_IN_VERSION),
        ('sha', c_char * MAX_NUM_CHARS_IN_VERSION),
        ('tag', c_char * MAX_NUM_CHARS_IN_VERSION),
    ]


class ManusHost(Structure):
    _fields_ = [
        ('hostName', c_char * MAX_NUM_CHARS_IN_HOST_NAME),
        ('ipAddress', c_char * MAX_NUM_CHARS_IN_IP_ADDRESS),
        ('manusCoreVersion', Version),
    ]


class TrackerId(Structure):
    _fields_ = [('id', c_char * MAX_NUM_CHARS_IN_TRACKER_ID)]


class TrackerData(Structure):
    _fields_ = [
        ('lastUpdateTime', ManusTimestamp),
        ('trackerId', TrackerId),
        ('userId', c_uint32),
        ('isHmd', c_bool),
        ('trackerType', c_int32),
        ('rotation', ManusQuaternion),
        ('position', ManusVec3),
        ('quality', c_int32),
    ]


# Stream callbacks: void (*)(const StreamInfo*)
RawSkeletonStreamCallback = CFUNCTYPE(None, POINTER(SkeletonStreamInfo))
TrackerStreamCallback = CFUNCTYPE(None, POINTER(TrackerStreamInfo))


# ---------------------------------------------------------------------------
# Logging (stdout parsed by Node backend's manus-sdk-service.js)
# ---------------------------------------------------------------------------
def log_info(msg):  print(f'INFO: {msg}',  flush=True)
def log_warn(msg):  print(f'WARN: {msg}',  file=sys.stderr, flush=True)
def log_error(msg): print(f'ERROR: {msg}', file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# DLL loading
# ---------------------------------------------------------------------------
def find_dll():
    env_path = os.environ.get('MANUS_SDK_DLL')
    if env_path and os.path.isfile(env_path):
        return os.path.abspath(env_path)

    script_dir = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.abspath(os.path.join(script_dir, '..', '..'))
    candidates = [
        os.path.join(script_dir, 'ManusSDK.dll'),
        os.path.join(repo_root, 'ManusSDK_v3.1.1', 'SDKMinimalClient_Windows', 'ManusSDK', 'lib', 'ManusSDK.dll'),
        os.path.join(repo_root, 'ManusSDK_v3.1.1', 'SDKClient_Windows', 'ManusSDK', 'lib', 'ManusSDK.dll'),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return os.path.abspath(c)
    raise FileNotFoundError(
        'ManusSDK.dll not found. Set MANUS_SDK_DLL or put the DLL in '
        'scripts/manus_sdk_client/ alongside this script. Searched: '
        + ', '.join(candidates)
    )


def load_sdk():
    dll_path = find_dll()
    sdk_dir = os.path.dirname(dll_path)
    if sys.platform == 'win32' and hasattr(os, 'add_dll_directory'):
        try:
            os.add_dll_directory(sdk_dir)
        except OSError:
            pass
    log_info(f'Loading SDK from {dll_path}')
    return C.CDLL(dll_path), dll_path


def bind_signatures(sdk):
    """Attach argtypes / restype so ctypes knows how to marshal each call."""
    # Init / shutdown
    sdk.CoreSdk_InitializeCore.restype = c_int32
    sdk.CoreSdk_InitializeIntegrated.restype = c_int32
    sdk.CoreSdk_ShutDown.restype = c_int32

    # Coordinate system (by VALUE)
    sdk.CoreSdk_InitializeCoordinateSystemWithVUH.argtypes = [CoordinateSystemVUH, c_bool]
    sdk.CoreSdk_InitializeCoordinateSystemWithVUH.restype = c_int32

    # Host discovery
    sdk.CoreSdk_LookForHosts.argtypes = [c_uint32, c_bool]
    sdk.CoreSdk_LookForHosts.restype = c_int32

    sdk.CoreSdk_GetNumberOfAvailableHostsFound.argtypes = [POINTER(c_uint32)]
    sdk.CoreSdk_GetNumberOfAvailableHostsFound.restype = c_int32

    sdk.CoreSdk_GetAvailableHostsFound.argtypes = [POINTER(ManusHost), c_uint32]
    sdk.CoreSdk_GetAvailableHostsFound.restype = c_int32

    # ConnectToHost takes ManusHost BY VALUE
    sdk.CoreSdk_ConnectToHost.argtypes = [ManusHost]
    sdk.CoreSdk_ConnectToHost.restype = c_int32

    # Callback registration
    sdk.CoreSdk_RegisterCallbackForRawSkeletonStream.argtypes = [RawSkeletonStreamCallback]
    sdk.CoreSdk_RegisterCallbackForRawSkeletonStream.restype = c_int32

    sdk.CoreSdk_RegisterCallbackForTrackerStream.argtypes = [TrackerStreamCallback]
    sdk.CoreSdk_RegisterCallbackForTrackerStream.restype = c_int32

    # Skeleton stream API
    sdk.CoreSdk_SetRawSkeletonHandMotion.argtypes = [c_int32]
    sdk.CoreSdk_SetRawSkeletonHandMotion.restype = c_int32

    sdk.CoreSdk_GetRawSkeletonInfo.argtypes = [c_uint32, POINTER(RawSkeletonInfo)]
    sdk.CoreSdk_GetRawSkeletonInfo.restype = c_int32

    sdk.CoreSdk_GetRawSkeletonData.argtypes = [c_uint32, POINTER(SkeletonNode), c_uint32]
    sdk.CoreSdk_GetRawSkeletonData.restype = c_int32

    # The C++ header takes a uint32_t& — map as pointer for ctypes.
    sdk.CoreSdk_GetRawSkeletonNodeCount.argtypes = [c_uint32, POINTER(c_uint32)]
    sdk.CoreSdk_GetRawSkeletonNodeCount.restype = c_int32

    sdk.CoreSdk_GetRawSkeletonNodeInfoArray.argtypes = [c_uint32, POINTER(NodeInfo), c_uint32]
    sdk.CoreSdk_GetRawSkeletonNodeInfoArray.restype = c_int32

    sdk.CoreSdk_GetTrackerData.argtypes = [c_uint32, POINTER(TrackerData)]
    sdk.CoreSdk_GetTrackerData.restype = c_int32

    # Tracker feed-in
    sdk.CoreSdk_SendDataForTrackers.argtypes = [POINTER(TrackerData), c_uint32]
    sdk.CoreSdk_SendDataForTrackers.restype = c_int32

    # Optional: glove-side lookup (not strictly needed since skeleton NodeInfo
    # has the side, but kept for parity with C++ client fallback path)
    try:
        sdk.CoreSdk_GetDataForGlove_UsingGloveId.restype = c_int32
        # Skip argtypes — we don't actually call it in the Python client
    except AttributeError:
        pass


# ---------------------------------------------------------------------------
# Main client
# ---------------------------------------------------------------------------
class ManusSdkClient:
    def __init__(self):
        self.running = True
        self.sdk = None
        self.config = self._load_config_from_env()

        # Skeleton callback scratch — populated inside the SDK callback thread,
        # drained by the main send loop.
        self._lock = threading.Lock()
        self._new_data = False
        self._next_frames = []         # list[dict] ready to send
        self._next_trackers = []       # list[dict] ready to send

        # NodeInfo cache per gloveId (static once glove connects)
        self._node_info_cache = {}     # gloveId -> list[NodeInfo]

        # Sockets
        self._out_sock = None
        self._tracker_sock = None
        self._tracker_thread = None

        self._frame_counter = 0
        self._logged_tracker = False
        self._logged_core_tracker = False

        # Hold a reference to the CFUNCTYPE wrapper so Python GC doesn't
        # collect it while Core holds a pointer to it.
        self._raw_skeleton_cb_ref = RawSkeletonStreamCallback(self._on_raw_skeleton_stream)
        self._tracker_cb_ref = TrackerStreamCallback(self._on_tracker_stream)

    @staticmethod
    def _load_config_from_env():
        mode = os.environ.get('MANUS_CONNECTION_MODE', 'local').strip().lower()
        if mode not in ('local', 'remote', 'integrated'):
            mode = 'local'
        rate = max(1, int(os.environ.get('MANUS_SEND_RATE', '60')))
        return {
            'connection_mode': mode,
            'out_host': os.environ.get('MANUS_OUT_HOST', '127.0.0.1'),
            'out_port': int(os.environ.get('MANUS_OUT_PORT', '9001')),
            'tracker_in_port': int(os.environ.get('MANUS_TRACKER_IN_PORT', '9002')),
            'send_interval_ms': max(1, 1000 // rate),
            'tracker_feed_enabled': os.environ.get('MANUS_TRACKER_FEED', '1') != '0',
            'user_id': int(os.environ.get('MANUS_USER_ID', '0')),
        }

    # ------------------------------------------------------------------
    # Init
    # ------------------------------------------------------------------
    def initialize(self):
        self.sdk, dll_path = load_sdk()
        bind_signatures(self.sdk)

        if self.config['connection_mode'] == 'integrated':
            rc = self.sdk.CoreSdk_InitializeIntegrated()
        else:
            rc = self.sdk.CoreSdk_InitializeCore()
        if rc != SDKReturnCode.Success:
            log_error(f'CoreSdk_Initialize failed: {rc}')
            return False

        rc = self.sdk.CoreSdk_RegisterCallbackForTrackerStream(self._tracker_cb_ref)
        if rc != SDKReturnCode.Success:
            log_warn(f'RegisterCallbackForTrackerStream failed: {rc}; Core tracker recording disabled')
        else:
            log_info('Registered Manus Core TrackerStream callback')

        rc = self.sdk.CoreSdk_RegisterCallbackForRawSkeletonStream(self._raw_skeleton_cb_ref)
        if rc != SDKReturnCode.Success:
            log_error(f'RegisterCallbackForRawSkeletonStream failed: {rc}')
            return False
        log_info('Registered Manus Core RawSkeletonStream callback')

        vuh = CoordinateSystemVUH(
            view=AxisView.ZFromViewer,
            up=AxisPolarity.PositiveY,
            handedness=Side.Left,
            unitScale=1.0,  # meters
        )
        rc = self.sdk.CoreSdk_InitializeCoordinateSystemWithVUH(vuh, True)
        if rc != SDKReturnCode.Success:
            log_error(f'CoreSdk_InitializeCoordinateSystemWithVUH failed: {rc}')
            return False

        log_info('Manus SDK initialized (world coords, Unity-compatible: LH/Y-up/Z-forward)')

        if not self._init_udp():
            return False
        return True

    def _init_udp(self):
        try:
            self._out_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except OSError as e:
            log_error(f'UDP out socket() failed: {e}')
            return False
        log_info(f'UDP out: {self.config["out_host"]}:{self.config["out_port"]}')

        if self.config['tracker_feed_enabled']:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.bind(('127.0.0.1', self.config['tracker_in_port']))
                # Non-blocking with short timeout so we can exit cleanly
                s.settimeout(0.5)
                self._tracker_sock = s
                self._tracker_thread = threading.Thread(
                    target=self._run_tracker_listener,
                    name='manus-tracker-listener',
                    daemon=True,
                )
                self._tracker_thread.start()
                log_info(f'UDP tracker-in: 127.0.0.1:{self.config["tracker_in_port"]}')
            except OSError as e:
                log_warn(f'Tracker-in bind({self.config["tracker_in_port"]}) failed: {e}; tracker feed disabled')
                self.config['tracker_feed_enabled'] = False

        return True

    def connect(self):
        if self.config['connection_mode'] == 'integrated':
            log_info('Integrated mode — no external Core connection needed')
            return True

        local = (self.config['connection_mode'] == 'local')
        for attempt in range(60):
            if not self.running:
                return False
            rc = self.sdk.CoreSdk_LookForHosts(1, local)
            if rc == SDKReturnCode.Success:
                n = c_uint32(0)
                rc2 = self.sdk.CoreSdk_GetNumberOfAvailableHostsFound(byref(n))
                if rc2 == SDKReturnCode.Success and n.value > 0:
                    hosts = (ManusHost * n.value)()
                    rc3 = self.sdk.CoreSdk_GetAvailableHostsFound(hosts, n.value)
                    if rc3 == SDKReturnCode.Success:
                        host = hosts[0]  # copied out by value
                        rc4 = self.sdk.CoreSdk_ConnectToHost(host)
                        if rc4 != SDKReturnCode.NotConnected:
                            host_name = bytes(host.hostName).split(b'\x00', 1)[0].decode('utf-8', errors='replace')
                            log_info(f'Connected to Manus Core: {host_name}')
                            return True
            log_warn(f'Manus Core not found yet — retrying in 1s (attempt {attempt + 1})')
            time.sleep(1)

        log_error('Failed to connect to Manus Core')
        return False

    # ------------------------------------------------------------------
    # Skeleton stream callback — runs on an SDK-owned thread
    # ------------------------------------------------------------------
    def _on_raw_skeleton_stream(self, p_info):
        try:
            if not p_info:
                return
            info = p_info.contents
            skeleton_count = info.skeletonsCount

            frames = []
            for i in range(skeleton_count):
                raw = RawSkeletonInfo()
                rc = self.sdk.CoreSdk_GetRawSkeletonInfo(i, byref(raw))
                if rc != SDKReturnCode.Success:
                    continue

                nodes_count = raw.nodesCount
                if nodes_count == 0:
                    continue

                nodes = (SkeletonNode * nodes_count)()
                rc = self.sdk.CoreSdk_GetRawSkeletonData(i, nodes, nodes_count)
                if rc != SDKReturnCode.Success:
                    continue

                node_info = self._get_node_info(raw.gloveId, nodes_count)

                # Build JSON-ready dict now so main thread only does UDP send
                frames.append(self._encode_raw_frame(raw, nodes, node_info, info.publishTime.time))

            if frames:
                with self._lock:
                    self._next_frames = frames + self._next_frames
                    self._new_data = True
        except Exception as e:
            # Never let an exception propagate back into native code
            log_warn(f'Skeleton callback error: {e}')

    def _on_tracker_stream(self, p_info):
        try:
            if not p_info:
                return
            info = p_info.contents
            tracker_count = info.trackerCount

            trackers = []
            for i in range(tracker_count):
                tracker = TrackerData()
                rc = self.sdk.CoreSdk_GetTrackerData(i, byref(tracker))
                if rc != SDKReturnCode.Success:
                    continue
                encoded = self._encode_tracker(tracker, info.publishTime.time)
                if encoded:
                    trackers.append(encoded)

            if trackers:
                if not self._logged_core_tracker:
                    first = trackers[0]
                    log_info(
                        'First Manus Core tracker stream '
                        f'role={first.get("role")}, trackerId={first.get("trackerId")}, '
                        f'userId={first.get("userId")}, trackerType={first.get("trackerType")}, '
                        f'quality={first.get("quality")}'
                    )
                    self._logged_core_tracker = True
                with self._lock:
                    self._next_trackers = trackers
                    self._new_data = True
        except Exception as e:
            log_warn(f'Tracker callback error: {e}')

    def _get_node_info(self, glove_id, expected_count):
        cached = self._node_info_cache.get(glove_id)
        if cached is not None and len(cached) == expected_count:
            return cached

        count = c_uint32(0)
        rc = self.sdk.CoreSdk_GetRawSkeletonNodeCount(glove_id, byref(count))
        if rc != SDKReturnCode.Success or count.value == 0 or count.value != expected_count:
            return None

        info_arr = (NodeInfo * count.value)()
        rc = self.sdk.CoreSdk_GetRawSkeletonNodeInfoArray(glove_id, info_arr, count.value)
        if rc != SDKReturnCode.Success:
            return None

        info_list = list(info_arr)
        self._node_info_cache[glove_id] = info_list
        return info_list

    @staticmethod
    def _bone_name(info):
        side = SIDE_STR.get(info.side, 'x')
        chain = ChainType._NAMES.get(info.chainType, 'unknown')
        joint = FingerJointType._NAMES.get(info.fingerJointType, '')
        name = f'{side}_{chain}'
        if joint:
            name += f'_{joint}'
        return name

    def _encode_raw_frame(self, raw_info, nodes, node_info, publish_time_ns):
        hand = 'unknown'
        if node_info:
            # Hand side comes from any bone on this glove
            for ni in node_info:
                if ni.side == Side.Left:
                    hand = 'left'
                    break
                if ni.side == Side.Right:
                    hand = 'right'
                    break

        bones = []
        for i, node in enumerate(nodes):
            p = node.transform.position
            r = node.transform.rotation
            if node_info and i < len(node_info):
                name = self._bone_name(node_info[i])
            else:
                name = f'node_{node.id}'
            bones.append({
                'name': name,
                'pos': [p.x, p.y, p.z],
                # Match C++ client output order: [x, y, z, w]
                'rot': [r.x, r.y, r.z, r.w],
            })

        return {
            'type': 'manus_skeleton',
            'hand': hand,
            'source': 'manus_sdk_raw',
            'skeletonType': 'raw',
            'coordinateFrame': 'manus_core_unity_world',
            'gloveId': int(raw_info.gloveId),
            'sourceTimestampNs': str(int(raw_info.publishTime.time)),
            'sourcePublishTimeNs': str(int(publish_time_ns)),
            'bones': bones,
        }

    @staticmethod
    def _tracker_id_to_string(tracker_id):
        raw = bytes(tracker_id.id)
        return raw.split(b'\x00', 1)[0].decode('utf-8', errors='replace')

    def _encode_tracker(self, tracker, publish_time_ns):
        tracker_type = int(tracker.trackerType)
        role = TRACKER_TYPE_ROLES.get(tracker_type)
        if not role:
            return None

        p = tracker.position
        r = tracker.rotation
        return {
            'type': 'manus_tracker',
            'source': 'manus_core_tracker_stream',
            'coordinateFrame': 'manus_core_unity_world',
            'pipeline': 'manus_tracker_stream',
            'role': role,
            'trackerType': TRACKER_TYPE_NAMES.get(tracker_type, str(tracker_type)),
            'trackerTypeId': tracker_type,
            'trackerId': self._tracker_id_to_string(tracker.trackerId),
            'userId': int(tracker.userId),
            'isHmd': bool(tracker.isHmd),
            'quality': TRACKING_QUALITY_NAMES.get(int(tracker.quality), str(int(tracker.quality))),
            'qualityId': int(tracker.quality),
            'sourceTimestampNs': str(int(tracker.lastUpdateTime.time)),
            'sourcePublishTimeNs': str(int(publish_time_ns)),
            'position': {'x': p.x, 'y': p.y, 'z': p.z},
            'rotation': {'w': r.w, 'x': r.x, 'y': r.y, 'z': r.z},
            'orientation': {'x': r.x, 'y': r.y, 'z': r.z, 'w': r.w},
        }

    # ------------------------------------------------------------------
    # Main send loop
    # ------------------------------------------------------------------
    def run(self):
        self.sdk.CoreSdk_SetRawSkeletonHandMotion(HandMotion.Auto)

        last_send_ms = 0
        send_interval_ms = self.config['send_interval_ms']

        while self.running:
            self._pump()
            now_ms = int(time.monotonic() * 1000)
            if now_ms - last_send_ms < send_interval_ms:
                time.sleep(0.001)
                continue
            last_send_ms = now_ms

    def _pump(self):
        with self._lock:
            if not self._new_data:
                return
            frames = self._next_frames
            trackers = self._next_trackers
            self._next_frames = []
            self._next_trackers = []
            self._new_data = False

        now_ms = int(time.time() * 1000)
        packets = frames + trackers
        for packet in packets:
            packet['timestamp'] = now_ms
            try:
                payload = json.dumps(packet, separators=(',', ':')).encode('utf-8')
                self._out_sock.sendto(payload, (self.config['out_host'], self.config['out_port']))
            except OSError as e:
                log_warn(f'UDP send failed: {e}')

        self._frame_counter += len(packets)
        if self._frame_counter and self._frame_counter % 300 == 0:
            log_info(f'Forwarded {self._frame_counter} Manus UDP packets')

    # ------------------------------------------------------------------
    # Tracker feed-in (UDP in → CoreSdk_SendDataForTrackers)
    # ------------------------------------------------------------------
    @staticmethod
    def _tracker_type_from_role(role):
        r = role.lower()
        if 'left_wrist' in r or 'left_hand' in r or r == 'left':
            return TrackerType.LeftHand
        if 'right_wrist' in r or 'right_hand' in r or r == 'right':
            return TrackerType.RightHand
        if 'head' in r or 'chest' in r:
            return TrackerType.Head
        if 'waist' in r or 'hip' in r:
            return TrackerType.Waist
        if 'left_foot' in r:
            return TrackerType.LeftFoot
        if 'right_foot' in r:
            return TrackerType.RightFoot
        return TrackerType.Unknown

    def _run_tracker_listener(self):
        while self.running and self._tracker_sock is not None:
            try:
                data, _addr = self._tracker_sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                self._feed_tracker(data)
            except Exception as e:
                log_warn(f'Tracker feed error: {e}')

    def _feed_tracker(self, payload):
        try:
            obj = json.loads(payload.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return

        role = obj.get('role')
        pos = obj.get('position')
        rot = obj.get('orientation')
        if not role or not isinstance(pos, dict) or not isinstance(rot, dict):
            return

        td = TrackerData()
        tid = f'vive_{role}'.encode('utf-8')[:MAX_NUM_CHARS_IN_TRACKER_ID - 1]
        td.trackerId.id = tid
        td.userId = self.config['user_id']
        td.isHmd = False
        td.trackerType = self._tracker_type_from_role(role)
        td.position = ManusVec3(float(pos.get('x', 0)), float(pos.get('y', 0)), float(pos.get('z', 0)))
        td.rotation = ManusQuaternion(
            float(rot.get('w', 1)),
            float(rot.get('x', 0)),
            float(rot.get('y', 0)),
            float(rot.get('z', 0)),
        )
        td.quality = TrackingQuality.Trackable

        self.sdk.CoreSdk_SendDataForTrackers(byref(td), 1)

        if not self._logged_tracker:
            log_info(
                f'First Vive tracker forwarded — role={role}, '
                f'trackerType={td.trackerType}, userId={td.userId}'
            )
            self._logged_tracker = True

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------
    def shutdown(self):
        self.running = False

        if self._tracker_sock is not None:
            try:
                self._tracker_sock.close()
            except OSError:
                pass
            self._tracker_sock = None

        if self._tracker_thread is not None:
            self._tracker_thread.join(timeout=2.0)
            self._tracker_thread = None

        if self._out_sock is not None:
            try:
                self._out_sock.close()
            except OSError:
                pass
            self._out_sock = None

        if self.sdk is not None:
            try:
                self.sdk.CoreSdk_ShutDown()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    log_info('manus_sdk_client (python) starting...')
    client = ManusSdkClient()

    def _handle_signal(_signum, _frame):
        client.running = False

    try:
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
    except (ValueError, AttributeError):
        pass

    try:
        if not client.initialize():
            log_error('Initialization failed.')
            return 1
        if not client.connect():
            return 2
        log_info('Streaming Manus skeleton → UDP. Press Ctrl+C to stop.')
        client.run()
        return 0
    finally:
        client.shutdown()


if __name__ == '__main__':
    sys.exit(main())
