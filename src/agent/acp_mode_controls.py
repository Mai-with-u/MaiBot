"""ACP 会话模式与配置选项的按接收序同步、更新及 WebUI 显式切换。"""

from copy import deepcopy
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from .acp import ACPConnection as _REAL_ACP_CONNECTION

if TYPE_CHECKING:
    from .acp_helpers import _AcpAgentTypingBase as _MixinBase
else:
    _MixinBase = object


class _AcpModeControlMixin(_MixinBase):
    """封装 ACP 会话原生 modes 与 configOptions 的状态同步与手动切换。"""

    def _session_mode_snapshot(self, scope_key: str) -> Dict[str, Any]:
        return deepcopy(self._raw_session_mode_meta.get(scope_key, {}))

    def _next_mode_rev(self) -> int:
        self._mode_rev_counter += 1
        return self._mode_rev_counter

    def _active_wire_update_seq(self) -> int:
        conn = self.connection
        seq = getattr(conn, "_current_update_seq", 0) if conn is not None else 0
        return seq if isinstance(seq, int) and seq > 0 else 0

    def _bump_scope_channel_rev(
        self,
        scope_key: str,
        channels: Sequence[Tuple[str, str]],
        *,
        wire_seq: int = 0,
    ) -> int:
        rev = self._next_mode_rev()
        ch_map = self._scope_channel_revs.setdefault(scope_key, {})
        wire_map = self._scope_channel_wire_seqs.setdefault(scope_key, {})
        direct_map = self._scope_channel_direct_revs.setdefault(scope_key, {})
        for ch in channels:
            ch_map[ch] = rev
            if wire_seq > 0:
                if wire_seq > wire_map.get(ch, 0):
                    wire_map[ch] = wire_seq
            else:
                direct_map[ch] = rev
        return rev

    def _scope_channel_ver(self, scope_key: str, channel: Tuple[str, str]) -> Tuple[int, int, int]:
        return (
            self._scope_channel_wire_seqs.get(scope_key, {}).get(channel, 0),
            self._scope_channel_direct_revs.get(scope_key, {}).get(channel, 0),
            self._scope_channel_revs.get(scope_key, {}).get(channel, 0),
        )

    async def _request_mode_switch_with_seq(
        self,
        connection: Any,
        method: str,
        params: Dict[str, Any],
        timeout: float,
    ) -> Tuple[Any, Optional[int]]:
        """优先通过带传输层接收序的 request_with_seq 发送显式模式/配置切换请求。"""
        if (
            isinstance(connection, _REAL_ACP_CONNECTION)
            and type(connection).request is _REAL_ACP_CONNECTION.request
            and getattr(connection.request, "__func__", None) is _REAL_ACP_CONNECTION.request
        ):
            resp, resp_seq = await connection.request_with_seq(method, params, timeout)
            return resp, (resp_seq if isinstance(resp_seq, int) and resp_seq > 0 else None)
        return await connection.request(method, params, timeout), None

    def _clear_scope_mode_state(self, scope_key: str) -> None:
        self._raw_session_mode_meta.pop(scope_key, None)
        self._scope_channel_revs.pop(scope_key, None)
        self._scope_channel_wire_seqs.pop(scope_key, None)
        self._scope_channel_direct_revs.pop(scope_key, None)
        self.tracker.clear_session_controls(scope_key)

    def _record_raw_mode_state(
        self,
        scope_key: str,
        *,
        modes: Optional[Dict[str, Any]] = None,
        current_mode_id: Optional[str] = None,
        top_current_mode_id: Optional[str] = None,
        config_options: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        meta = self._raw_session_mode_meta.setdefault(scope_key, {})
        if isinstance(modes, dict):
            meta["modes"] = deepcopy(modes)
            reported_mode = str(modes.get("currentModeId") or "").strip()
            if reported_mode:
                meta["currentModeId"] = reported_mode
            elif isinstance(top_current_mode_id, str) and top_current_mode_id.strip():
                meta["currentModeId"] = top_current_mode_id.strip()
        elif isinstance(top_current_mode_id, str) and top_current_mode_id.strip():
            meta["currentModeId"] = top_current_mode_id.strip()
            cur_modes = meta.get("modes")
            if isinstance(cur_modes, dict):
                cur_modes["currentModeId"] = top_current_mode_id.strip()
        if isinstance(current_mode_id, str) and current_mode_id.strip():
            cleaned_mode = current_mode_id.strip()
            cur_modes = meta.get("modes")
            if isinstance(cur_modes, dict):
                cur_modes["currentModeId"] = cleaned_mode
            else:
                meta["modes"] = {"currentModeId": cleaned_mode, "availableModes": []}
            meta["currentModeId"] = cleaned_mode
        if isinstance(config_options, list):
            meta["configOptions"] = deepcopy([opt for opt in config_options if isinstance(opt, dict)])

    def _record_and_sync_modes(
        self,
        scope_key: str,
        modes: Dict[str, Any],
        *,
        top_current_mode_id: Optional[str] = None,
    ) -> None:
        effective_modes = deepcopy(modes)
        if not str(effective_modes.get("currentModeId") or "").strip() and isinstance(top_current_mode_id, str):
            if top_current_mode_id.strip():
                effective_modes["currentModeId"] = top_current_mode_id.strip()
        self.tracker.set_session_modes(scope_key, effective_modes)
        self._record_raw_mode_state(scope_key, modes=effective_modes, top_current_mode_id=top_current_mode_id)

    def _record_and_sync_config_options(
        self,
        scope_key: str,
        raw_options: Sequence[Any],
    ) -> List[Dict[str, Any]]:
        """按 ACP v1 全量语义替换当前配置选项（移除不存在于新列表中的旧选项）。"""
        normalized_raw = [deepcopy(opt) for opt in raw_options if isinstance(opt, dict)]
        self._record_raw_mode_state(scope_key, config_options=normalized_raw)
        return self.tracker.set_session_config_options(scope_key, normalized_raw)

    def _apply_full_config_options_with_freshness(
        self,
        scope_key: str,
        raw_options: Sequence[Any],
        channel_fresh: Optional[Callable[[Tuple[str, str]], bool]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
        """按频道新鲜度应用全量 configOptions，既支持移除旧项也不让迟到回执覆盖更新的通知。"""
        incoming = [deepcopy(opt) for opt in raw_options if isinstance(opt, dict)]
        if channel_fresh is None:
            synced = self._record_and_sync_config_options(scope_key, incoming)
            touched: List[Tuple[str, str]] = [("config_list", "")]
            for opt in incoming:
                opt_id = str(opt.get("id") or "").strip()
                if opt_id:
                    touched.append(("config", opt_id))
            return synced, touched

        if not channel_fresh(("config_list", "")):
            return self.tracker.session_config_options(scope_key), []

        existing_raw = self._raw_session_mode_meta.get(scope_key, {}).get("configOptions")
        existing_by_id: Dict[str, Dict[str, Any]] = {}
        if isinstance(existing_raw, list):
            for opt in existing_raw:
                if isinstance(opt, dict):
                    oid = str(opt.get("id") or "").strip()
                    if oid:
                        existing_by_id[oid] = deepcopy(opt)

        merged_raw: List[Dict[str, Any]] = []
        touched = [("config_list", "")]
        for opt in incoming:
            oid = str(opt.get("id") or "").strip()
            if oid and not channel_fresh(("config", oid)) and oid in existing_by_id:
                merged_raw.append(existing_by_id[oid])
            else:
                merged_raw.append(opt)
                if oid:
                    touched.append(("config", oid))
        synced = self._record_and_sync_config_options(scope_key, merged_raw)
        return synced, touched

    def _apply_scalar_config_update_if_present(
        self,
        scope_key: str,
        config_id: str,
        value: Union[str, bool],
    ) -> bool:
        """当 session/set_config_option 仅返回标量值时，仅在选项仍存在于当前列表时更新，不复活已移除项。"""
        cleaned_id = config_id.strip()
        if not cleaned_id:
            return False
        raw_opts = self._raw_session_mode_meta.get(scope_key, {}).get("configOptions")
        if not isinstance(raw_opts, list):
            return False
        updated_raw = deepcopy(raw_opts)
        found = False
        for opt in updated_raw:
            if isinstance(opt, dict) and str(opt.get("id") or "").strip() == cleaned_id:
                opt["currentValue"] = value
                found = True
                break
        if not found:
            return False
        self._record_and_sync_config_options(scope_key, updated_raw)
        return True

    async def set_session_mode(self, scope_key: str, mode_id: str) -> Dict[str, Any]:
        """向外部 ACP 会话发送 session/set_mode 并按传输层接收序刷新模式与配置状态。"""
        connection = self.connection
        session_id = self._open_sessions.get(scope_key)
        if connection is None or connection.failure is not None or not session_id:
            raise ValueError("目标聊天尚未建立活动的外部 ACP 会话。")
        pre_direct_revs = dict(self._scope_channel_direct_revs.get(scope_key, {}))
        resp, resp_wire_seq = await self._request_mode_switch_with_seq(
            connection,
            "session/set_mode",
            {"sessionId": session_id, "modeId": mode_id},
            self.config.acp_timeout,
        )
        if self.connection is not connection or self._open_sessions.get(scope_key) != session_id:
            raise ValueError("目标 ACP 会话在切换期间已变更或重置，请刷新后重试。")

        def _is_channel_fresh(ch_key: Tuple[str, str]) -> bool:
            if resp_wire_seq is None:
                return True
            live_wire, live_direct, _live_total = self._scope_channel_ver(scope_key, ch_key)
            return live_wire <= resp_wire_seq and live_direct == pre_direct_revs.get(ch_key, 0)

        mode_fresh = _is_channel_fresh(("mode", ""))
        actual_mode = mode_id
        mode_touched: List[Tuple[str, str]] = []
        if mode_fresh:
            mode_touched.append(("mode", ""))
            if isinstance(resp, dict):
                resp_top_mode = (
                    resp["currentModeId"].strip()
                    if isinstance(resp.get("currentModeId"), str) and resp["currentModeId"].strip()
                    else None
                )
                if isinstance(resp.get("modes"), dict):
                    self._record_and_sync_modes(scope_key, resp["modes"], top_current_mode_id=resp_top_mode)
                    reported = str(resp["modes"].get("currentModeId") or "").strip()
                    if reported:
                        actual_mode = reported
                    elif resp_top_mode:
                        actual_mode = resp_top_mode
                elif resp_top_mode is not None:
                    actual_mode = resp_top_mode
                    self.tracker.update_current_mode(scope_key, actual_mode)
                    self._record_raw_mode_state(scope_key, top_current_mode_id=actual_mode)
                else:
                    self.tracker.update_current_mode(scope_key, mode_id)
                    self._record_raw_mode_state(scope_key, current_mode_id=mode_id)
            else:
                self.tracker.update_current_mode(scope_key, mode_id)
                self._record_raw_mode_state(scope_key, current_mode_id=mode_id)
        if isinstance(resp, dict) and isinstance(resp.get("configOptions"), list):
            _synced_opts, cfg_touched_from_mode = self._apply_full_config_options_with_freshness(
                scope_key,
                resp["configOptions"],
                _is_channel_fresh,
            )
            mode_touched.extend(cfg_touched_from_mode)
        if mode_touched:
            self._bump_scope_channel_rev(scope_key, mode_touched, wire_seq=resp_wire_seq or 0)

        mode_result: Dict[str, Any] = {
            "updated": True,
            "scope_key": scope_key,
            "chat_id": self.chat_id_for_scope(scope_key),
            "session_id": session_id,
            "mode_id": actual_mode,
        }
        if self._open_sessions.get(scope_key) == session_id:
            live_snap = self._session_mode_snapshot(scope_key)
            live_modes = live_snap.get("modes")
            if isinstance(live_modes, dict) and str(live_modes.get("currentModeId") or "").strip():
                mode_result["mode_id"] = str(live_modes["currentModeId"]).strip()
            elif isinstance(live_snap.get("currentModeId"), str) and live_snap["currentModeId"].strip():
                mode_result["mode_id"] = live_snap["currentModeId"].strip()
            mode_result["config_options"] = self.tracker.session_config_options(scope_key)
        return mode_result

    async def set_session_config(
        self,
        scope_key: str,
        config_id: str,
        value: Union[str, bool],
    ) -> Dict[str, Any]:
        """向外部 ACP 会话发送 session/set_config_option 并按传输层接收序刷新配置选项状态。"""
        connection = self.connection
        session_id = self._open_sessions.get(scope_key)
        if connection is None or connection.failure is not None or not session_id:
            raise ValueError("目标聊天尚未建立活动的外部 ACP 会话。")
        cfg_id_clean = config_id.strip()
        payload: Dict[str, Any] = {
            "sessionId": session_id,
            "configId": config_id,
            "value": value,
        }
        if isinstance(value, bool):
            payload["type"] = "boolean"
        pre_direct_revs = dict(self._scope_channel_direct_revs.get(scope_key, {}))
        resp, resp_wire_seq = await self._request_mode_switch_with_seq(
            connection,
            "session/set_config_option",
            payload,
            self.config.acp_timeout,
        )
        if self.connection is not connection or self._open_sessions.get(scope_key) != session_id:
            raise ValueError("目标 ACP 会话在切换期间已变更或重置，请刷新后重试。")

        def _is_channel_fresh(ch_key: Tuple[str, str]) -> bool:
            if resp_wire_seq is None:
                return True
            live_wire, live_direct, _live_total = self._scope_channel_ver(scope_key, ch_key)
            return live_wire <= resp_wire_seq and live_direct == pre_direct_revs.get(ch_key, 0)

        target_fresh = _is_channel_fresh(("config", cfg_id_clean))
        mode_fresh = _is_channel_fresh(("mode", ""))
        cfg_touched: List[Tuple[str, str]] = []
        if isinstance(resp, dict) and mode_fresh:
            resp_top_mode = (
                resp["currentModeId"].strip()
                if isinstance(resp.get("currentModeId"), str) and resp["currentModeId"].strip()
                else None
            )
            if isinstance(resp.get("modes"), dict):
                self._record_and_sync_modes(scope_key, resp["modes"], top_current_mode_id=resp_top_mode)
                cfg_touched.append(("mode", ""))
            elif resp_top_mode is not None:
                self.tracker.update_current_mode(scope_key, resp_top_mode)
                self._record_raw_mode_state(scope_key, top_current_mode_id=resp_top_mode)
                cfg_touched.append(("mode", ""))
        updated_options: Optional[List[Dict[str, Any]]] = None
        actual_value: Union[str, bool] = value
        if isinstance(resp, dict) and isinstance(resp.get("configOptions"), list):
            updated_options, full_touched = self._apply_full_config_options_with_freshness(
                scope_key,
                resp["configOptions"],
                _is_channel_fresh,
            )
            cfg_touched.extend(full_touched)
        elif target_fresh:
            if isinstance(resp, dict) and ("currentValue" in resp or "value" in resp):
                raw_v = resp.get("currentValue") if "currentValue" in resp else resp.get("value")
                eff_val: Union[str, bool] = raw_v if isinstance(raw_v, (str, bool)) else value
            else:
                eff_val = value
            if self._apply_scalar_config_update_if_present(scope_key, config_id, eff_val):
                actual_value = eff_val
                cfg_touched.append(("config", cfg_id_clean))
        if cfg_touched:
            self._bump_scope_channel_rev(scope_key, cfg_touched, wire_seq=resp_wire_seq or 0)

        live_mode_id: Optional[str] = None
        if self._open_sessions.get(scope_key) == session_id:
            updated_options = self.tracker.session_config_options(scope_key)
            live_snap = self._session_mode_snapshot(scope_key)
            live_modes = live_snap.get("modes")
            if isinstance(live_modes, dict) and str(live_modes.get("currentModeId") or "").strip():
                live_mode_id = str(live_modes["currentModeId"]).strip()
            elif isinstance(live_snap.get("currentModeId"), str) and live_snap["currentModeId"].strip():
                live_mode_id = live_snap["currentModeId"].strip()
            for opt in updated_options:
                if str(opt.get("id") or "").strip() == cfg_id_clean and "current_value" in opt:
                    raw_live_v = opt["current_value"]
                    if isinstance(raw_live_v, (str, bool)):
                        actual_value = raw_live_v
                        break
        result_payload: Dict[str, Any] = {
            "updated": True,
            "scope_key": scope_key,
            "chat_id": self.chat_id_for_scope(scope_key),
            "session_id": session_id,
            "config_id": config_id,
            "value": actual_value,
        }
        if updated_options is not None:
            result_payload["config_options"] = updated_options
        if live_mode_id is not None:
            result_payload["mode_id"] = live_mode_id
        return result_payload
