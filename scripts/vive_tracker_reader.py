"""Vive Tracker OpenXR 采集模块。

两种输出模式：
  --json   以 JSON Lines 写到 stdout（供 Node.js 后端解析）
  默认     人类可读格式打印到终端（独立调试用）

通过 --rate 控制输出频率（默认 10 Hz），避免刷屏和不必要的 IO 开销。
"""
import argparse
import ctypes
from ctypes import cast, byref, POINTER
import json
import platform
import sys
import time
import threading

try:
    import xr
except Exception:
    xr = None


def _get_vive_tracker_extension_name():
    name = getattr(xr, "HTCX_VIVE_TRACKER_INTERACTION_EXTENSION_NAME", None)
    if name:
        return name
    ext = getattr(getattr(xr, "extension", None), "HTCX_vive_tracker_interaction", None)
    if ext and hasattr(ext, "NAME"):
        return ext.NAME
    return "XR_HTCX_vive_tracker_interaction"


def _get_xr_time_now(instance):
    if platform.system().lower().startswith("win"):
        counter = ctypes.c_longlong()
        if ctypes.windll.kernel32.QueryPerformanceCounter(ctypes.byref(counter)):
            try:
                return xr.Time(xr.convert_win32_performance_counter_to_time_khr(instance, counter))
            except Exception:
                pass
    return xr.Time(1)


VIVE_UI_ROLES = ["right_wrist", "left_wrist", "chest"]

_ALL_ROLES = [
    "handheld_object", "left_foot", "right_foot", "left_shoulder", "right_shoulder",
    "left_elbow", "right_elbow", "left_wrist", "right_wrist",
    "left_knee", "right_knee", "waist", "chest", "camera", "keyboard",
]


def run_vive_tracker_loop(on_pose_callback, stop_event=None):
    """Vive Tracker 采集主循环。

    Args:
        on_pose_callback: callable(role, x, y, z, qw, qx, qy, qz)
        stop_event: threading.Event，置位时退出循环
    """
    if xr is None:
        print("错误: 未安装 pyopenxr (xr) 模块", file=sys.stderr)
        return

    if stop_event is None:
        stop_event = threading.Event()

    class _Ctx:
        session_state = xr.SessionState.IDLE
        session_is_running = False
        exit_render_loop = False
        instance = None
        session = None
        space = None
        default_action_set = None
        action_sets = []

        def poll_xr_events(self):
            self.exit_render_loop = False
            while True:
                try:
                    event_buffer = xr.poll_event(self.instance)
                    try:
                        event_type = xr.StructureType(event_buffer.type)
                    except ValueError:
                        continue
                    if event_type == xr.StructureType.EVENT_DATA_INSTANCE_LOSS_PENDING:
                        self.exit_render_loop = True
                    elif event_type == xr.StructureType.EVENT_DATA_SESSION_STATE_CHANGED \
                            and self.session is not None:
                        event = cast(byref(event_buffer),
                                     POINTER(xr.EventDataSessionStateChanged)).contents
                        self.session_state = xr.SessionState(event.state)
                        if self.session_state == xr.SessionState.READY:
                            xr.begin_session(self.session,
                                             begin_info=xr.SessionBeginInfo(
                                                 xr.ViewConfigurationType.PRIMARY_STEREO))
                            self.session_is_running = True
                        elif self.session_state == xr.SessionState.STOPPING:
                            self.session_is_running = False
                            xr.end_session(self.session)
                        elif self.session_state in (xr.SessionState.EXITING,
                                                    xr.SessionState.LOSS_PENDING):
                            self.exit_render_loop = True
                except xr.EventUnavailable:
                    break

    instance = None
    session = None
    try:
        instance = xr.create_instance(
            create_info=xr.InstanceCreateInfo(
                enabled_extension_names=[
                    xr.MND_HEADLESS_EXTENSION_NAME,
                    _get_vive_tracker_extension_name(),
                    xr.KHR_WIN32_CONVERT_PERFORMANCE_COUNTER_TIME_EXTENSION_NAME,
                ],
            ),
        )
    except Exception as e:
        print(f"错误: 无法创建 OpenXR 实例: {e}", file=sys.stderr)
        return

    try:
        system_id = xr.get_system(
            instance=instance,
            get_info=xr.SystemGetInfo(form_factor=xr.FormFactor.HEAD_MOUNTED_DISPLAY),
        )
        session = xr.create_session(
            instance=instance,
            create_info=xr.SessionCreateInfo(system_id=system_id),
        )
        space = xr.create_reference_space(
            session=session,
            create_info=xr.ReferenceSpaceCreateInfo(
                reference_space_type=xr.ReferenceSpaceType.STAGE,
                pose_in_reference_space=xr.Posef(
                    orientation=xr.Quaternionf(0, 0, 0, 1),
                    position=xr.Vector3f(0, 0, 0),
                ),
            ),
        )
        default_action_set = xr.create_action_set(
            instance=instance,
            create_info=xr.ActionSetCreateInfo(
                action_set_name="default_action_set",
                localized_action_set_name="Default Action Set",
                priority=0,
            ),
        )
        ctx = _Ctx()
        ctx.instance = instance
        ctx.session = session
        ctx.space = space
        ctx.default_action_set = default_action_set
        ctx.action_sets.append(default_action_set)

        role_path_strings = [f"/user/vive_tracker_htcx/role/{r}" for r in _ALL_ROLES]
        role_paths = (xr.Path * len(role_path_strings))(
            *[xr.string_to_path(instance, s) for s in role_path_strings]
        )
        pose_action = xr.create_action(
            action_set=default_action_set,
            create_info=xr.ActionCreateInfo(
                action_type=xr.ActionType.POSE_INPUT,
                action_name="tracker_pose",
                localized_action_name="Tracker Pose",
                count_subaction_paths=len(role_paths),
                subaction_paths=role_paths,
            ),
        )
        suggested_bindings = (xr.ActionSuggestedBinding * len(role_path_strings))(
            *[xr.ActionSuggestedBinding(
                pose_action,
                xr.string_to_path(instance, f"{rp}/input/grip/pose")
            ) for rp in role_path_strings],
        )
        xr.suggest_interaction_profile_bindings(
            instance=instance,
            suggested_bindings=xr.InteractionProfileSuggestedBinding(
                interaction_profile=xr.string_to_path(
                    instance, "/interaction_profiles/htc/vive_tracker_htcx"),
                count_suggested_bindings=len(suggested_bindings),
                suggested_bindings=suggested_bindings,
            ),
        )
        tracker_spaces = (xr.Space * len(role_paths))(
            *[xr.create_action_space(
                session=session,
                create_info=xr.ActionSpaceCreateInfo(action=pose_action, subaction_path=rp)
            ) for rp in role_paths],
        )
        role_to_idx = {r: i for i, r in enumerate(_ALL_ROLES)}
        active_indices = [role_to_idx[r] for r in VIVE_UI_ROLES if r in role_to_idx]

        xr.attach_session_action_sets(
            session=session,
            attach_info=xr.SessionActionSetsAttachInfo(
                count_action_sets=len(ctx.action_sets),
                action_sets=(xr.ActionSet * len(ctx.action_sets))(*ctx.action_sets),
            ),
        )

        print(f"正在监听 Tracker 角色: {VIVE_UI_ROLES}", file=sys.stderr)
        print("等待 OpenXR session 进入 FOCUSED 状态...", file=sys.stderr)

        while not stop_event.is_set():
            ctx.poll_xr_events()
            if ctx.exit_render_loop:
                break
            if ctx.session_is_running and ctx.session_state in (
                    xr.SessionState.VISIBLE, xr.SessionState.FOCUSED):
                try:
                    frame_state = xr.wait_frame(session)
                    xr.begin_frame(session)
                    active_set = xr.ActiveActionSet(
                        action_set=default_action_set, subaction_path=xr.NULL_PATH)
                    xr.sync_actions(
                        session=session,
                        sync_info=xr.ActionsSyncInfo(
                            count_active_action_sets=1,
                            active_action_sets=ctypes.pointer(active_set),
                        ),
                    )
                    locate_time = frame_state.predicted_display_time
                    if int(locate_time) <= 0:
                        locate_time = _get_xr_time_now(instance)
                    for idx in active_indices:
                        loc = xr.locate_space(
                            space=tracker_spaces[idx], base_space=space, time=locate_time)
                        if loc.location_flags & xr.SPACE_LOCATION_POSITION_VALID_BIT:
                            pos = loc.pose.position
                            q = loc.pose.orientation
                            on_pose_callback(
                                _ALL_ROLES[idx],
                                float(pos.x), float(pos.y), float(pos.z),
                                float(q.w), float(q.x), float(q.y), float(q.z),
                            )
                    xr.end_frame(
                        session,
                        frame_end_info=xr.FrameEndInfo(
                            display_time=frame_state.predicted_display_time,
                            environment_blend_mode=xr.EnvironmentBlendMode.OPAQUE,
                            layers=[],
                        ),
                    )
                except Exception:
                    pass
            else:
                time.sleep(0.05)
    finally:
        for obj, name in [(session, 'session'), (instance, 'instance')]:
            if obj is not None:
                try:
                    getattr(xr, f'destroy_{name}')(obj)
                except Exception:
                    pass


def make_json_callback(output_rate_hz=10):
    """创建一个限速的 JSON Lines 回调，输出到 stdout。"""
    min_interval = 1.0 / max(1, output_rate_hz)
    last_emit = {}

    def callback(role, x, y, z, qw, qx, qy, qz):
        now = time.monotonic()
        prev = last_emit.get(role, 0.0)
        if now - prev < min_interval:
            return
        last_emit[role] = now
        timestamp_ms = int(time.time() * 1000)

        line = json.dumps({
            "type": "pose",
            "role": role,
            "position": {"x": round(x, 5), "y": round(y, 5), "z": round(z, 5)},
            "orientation": {"w": round(qw, 5), "x": round(qx, 5), "y": round(qy, 5), "z": round(qz, 5)},
            "timestamp": timestamp_ms,
            "timestamp_ms": timestamp_ms
        }, ensure_ascii=False)
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    return callback


def make_print_callback(output_rate_hz=10):
    """创建一个限速的可读格式回调，输出到终端。"""
    min_interval = 1.0 / max(1, output_rate_hz)
    last_emit = {}

    def callback(role, x, y, z, qw, qx, qy, qz):
        now = time.monotonic()
        prev = last_emit.get(role, 0.0)
        if now - prev < min_interval:
            return
        last_emit[role] = now

        print(f"[{role:>12s}]  pos=({x:+.4f}, {y:+.4f}, {z:+.4f})  "
              f"quat=({qw:+.4f}, {qx:+.4f}, {qy:+.4f}, {qz:+.4f})")

    return callback


if __name__ == "__main__":
    import signal

    parser = argparse.ArgumentParser(description="Vive Tracker 坐标采集")
    parser.add_argument("--json", action="store_true", help="JSON Lines 输出模式（供后端解析）")
    parser.add_argument("--rate", type=float, default=10, help="输出频率 Hz（默认 10）")
    args = parser.parse_args()

    stop = threading.Event()

    def _on_sigint(sig, frame):
        print("\n停止采集...", file=sys.stderr)
        stop.set()

    signal.signal(signal.SIGINT, _on_sigint)

    if args.json:
        cb = make_json_callback(output_rate_hz=args.rate)
    else:
        print("=== Vive Tracker 坐标实时显示 ===")
        print(f"输出频率: {args.rate} Hz")
        print("-" * 60)
        cb = make_print_callback(output_rate_hz=args.rate)

    run_vive_tracker_loop(on_pose_callback=cb, stop_event=stop)
    print("已退出。", file=sys.stderr)
