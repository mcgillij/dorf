extends Control

@export var http: AwaitableHTTPRequest
# Dedicated node for the 0.5s avatar-state poll: sharing one HTTPRequest with
# query requests made sends fail with ERR_BUSY whenever a poll was mid-flight.
@export var state_http: AwaitableHTTPRequest

@onready var dorf: AnimatedSprite2D = %dorf
@onready var prompt_window = $TextInputWindow

var window_out := false
var fastapi_endpoint := ""
var api_token := ""
var dorf_idle := load("res://assets/images/dorf.png")
var dorf_talking := load("res://assets/images/dorf_talking.png")
var dorf_thinking := load("res://assets/images/dorf_thinking.png")
var APP_VERSION := str(ProjectSettings.get_setting("application/config/version", "0.1.0"))

const DEFAULT_UPDATE_URL := "https://api.github.com/repos/mcgillij/dorf/releases/latest"
const UPDATE_URL_ENV := "DORF_UPDATE_URL"
const DEFAULT_SUMMON_PATH := "user://dorf_summon"
const SUMMON_PATH_ENV := "DORF_SUMMON_FILE"
const NOTIFICATION_TIMEOUT_S := 5
const PET_REACTION_S := 0.8
const BASE_PET_SCALE := Vector2(0.25, 0.25)
const HOVER_PET_SCALE := Vector2(0.265, 0.265)
const DRAG_PET_SCALE := Vector2(0.27, 0.27)
const STATE_POLL_S := 0.5
const STATE_BACKOFF_MAX_S := 8.0
const STATE_BACKOFF_HARD_MAX_S := 30.0
const DEFAULT_MEMORY_PATH := "user://dorf_memory.cfg"
const MEMORY_PATH_ENV := "DORF_MEMORY_FILE"
const DEFAULT_SETTINGS_PATH := "user://dorf_settings.cfg"
const SETTINGS_PATH_ENV := "DORF_SETTINGS_FILE"
const DEFAULT_HISTORY_PATH := "user://dorf_history.cfg"
const HISTORY_PATH_ENV := "DORF_HISTORY_FILE"
const DEFAULT_REQUEST_PATH := "user://dorf_request.cfg"
const REQUEST_PATH_ENV := "DORF_REQUEST_FILE"
const DEFAULT_WINDOW_PATH := "user://dorf_window.cfg"
const WINDOW_PATH_ENV := "DORF_WINDOW_FILE"
const HISTORY_LIMIT := 50
const SESSION_ID_PATTERN := "^[A-Za-z0-9_-]{1,128}$"
const REQUEST_RETRY_WINDOW_MS := 60 * 60 * 1000
const TTS_POLL_INTERVAL_S := 2.0
const TTS_BUDGET_S := 30.0  # synthesis takes seconds; give it room
const FETCH_CHUNK_TIMEOUT_S := 5.0
const STATUS_TIMEOUT_S := 2.5
const ACTIVE_WAIT_BUDGET_MS := 135_000
const MENU_SETTINGS := 1
const MENU_HISTORY := 2
const MENU_MUTE := 3
const MENU_RESET_POSITION := 4
const MENU_ALWAYS_ON_TOP := 5
const MENU_QUIT := 6
const MENU_ABOUT := 7
const MENU_HIDE_FROM_TASKBAR := 8

var _state_poll_interval := STATE_POLL_S
var time_accumulator: float = 0.0
# Last known avatar state; kept on failed polls so a transient api outage
# doesn't snap the pet back to idle.
var current_state := "idle"

var _tts_player: AudioStreamPlayer
var _tts_http: AwaitableHTTPRequest
var _status_http: AwaitableHTTPRequest
var _cancel_http: AwaitableHTTPRequest
var _cap_http: AwaitableHTTPRequest
var _probe_http: AwaitableHTTPRequest
var _update_http: AwaitableHTTPRequest
var _settings_window
var _history_window
var _about_window
var _pet_menu: PopupMenu
var _new_reply_badge: Label
var _status_indicator: StatusIndicator
var _linux_tray_pid := -1
var _reaction_timer: Timer
var _reaction_tween: Tween
var _hover_tween: Tween
var _drag_tween: Tween
var _reaction_active := false
var _drag_active := false
var _hovered := false
var _notifications_enabled := false
var _hide_from_taskbar := true
var _summon_check_accum := 0.0
var update_url := DEFAULT_UPDATE_URL
var summon_path := ""
# A newly submitted query invalidates an older audio download.
var _tts_fetch_seq := 0
var _tts_loading := false
# Keep the ID after a transient audio timeout so Replay can retry just the WAV.
var _answer_audio_id := ""
var _play_when_ready := false
var _audio_muted := false
var _audio_volume := 1.0
var _request_in_progress := false
var _submitted_prompt := ""
var _request_key := ""
var _response_id := ""
var _retry_deadline_ms := 0
var _retry_deadline_wall_ms := 0
var _memory_session_id := ""
var memory_path := ""
var settings_path := ""
var history_path := ""
var request_path := ""
var window_path := ""

var _capabilities: Dictionary = {}
var _caps_loaded := false
var _followup_question := ""
var _followup_answer := ""
var _quick_check_id := ""
var _submitted_speech_deferred := false
var _speech_needs_request := false
var _answer_text := ""
var _answer_prompt := ""
var _answer_links: Array = []
var _history: Array = []
var last_export_path := ""

var _wait_token := 0
var _wait_active := false
var _wait_until_ms := 0
var _paused := false
var _cancel_in_progress := false
var _last_state: Dictionary = {}

var _auto_open := false
var _server_tokens: Dictionary = {}
var _settings_url := ""
var _state_failures := 0
var _health_probe_in_flight := false
var _connection_offline := false
var _connection_status := "Checking connection…"
var _retryable := false
var _server_version := ""
var _server_git_sha := ""
var _unseen_reply := false
var _pulse_time := 0.0

func _ready() -> void:
	settings_path = _resolve_override_path(SETTINGS_PATH_ENV, DEFAULT_SETTINGS_PATH)
	history_path = _resolve_override_path(HISTORY_PATH_ENV, DEFAULT_HISTORY_PATH)
	request_path = _resolve_override_path(REQUEST_PATH_ENV, DEFAULT_REQUEST_PATH)
	window_path = _resolve_override_path(WINDOW_PATH_ENV, DEFAULT_WINDOW_PATH)
	summon_path = _resolve_override_path(SUMMON_PATH_ENV, DEFAULT_SUMMON_PATH)
	var env_update := OS.get_environment(UPDATE_URL_ENV).strip_edges()
	if not env_update.is_empty():
		update_url = env_update
	_load_connection_settings(true)
	_load_memory_session()
	_capabilities = _default_capabilities()
	_tts_player = AudioStreamPlayer.new()
	add_child(_tts_player)
	_tts_player.finished.connect(_update_audio_controls)
	_tts_http = _new_http(5.0)
	_status_http = _new_http(STATUS_TIMEOUT_S)
	_cancel_http = _new_http(10.0)
	_cap_http = _new_http(5.0)
	_probe_http = _new_http(5.0)
	_update_http = _new_http(5.0)
	_reaction_timer = Timer.new()
	_reaction_timer.one_shot = true
	_reaction_timer.timeout.connect(_finish_pet_reaction)
	add_child(_reaction_timer)
	_build_settings_window()
	_build_history_window()
	_build_about_window()
	_build_pet_menu()
	_build_badge()
	_load_window_state()
	_build_status_indicator()
	_audio_muted = prompt_window.audio_muted
	_audio_volume = prompt_window.audio_volume
	_tts_player.volume_db = linear_to_db(maxf(_audio_volume, 0.001))
	_apply_capabilities_ui()
	_load_history_for_server()
	_load_request_record()
	connect_signals()
	_update_audio_controls()
	_update_request_controls()
	_update_connection_status("Checking connection…", false)
	_discover_capabilities()

func _resolve_override_path(env_name: String, default_path: String) -> String:
	var override_path := OS.get_environment(env_name)
	if not override_path.is_empty():
		return override_path
	return default_path

func _new_http(timeout_s: float) -> AwaitableHTTPRequest:
	var node := AwaitableHTTPRequest.new()
	node.timeout = timeout_s
	add_child(node)
	return node

func _build_settings_window() -> void:
	_settings_window = preload("res://prefab/settings_window.gd").new()
	add_child(_settings_window)
	_settings_window.saved.connect(_on_settings_saved)
	_settings_window.test_requested.connect(_on_settings_test_requested)
	_settings_window.about_requested.connect(_on_about_requested)

func _build_about_window() -> void:
	_about_window = preload("res://prefab/about_window.gd").new()
	add_child(_about_window)
	_about_window.update_check_requested.connect(_check_for_updates)
	_about_window.open_releases_requested.connect(_on_open_releases)

func _build_history_window() -> void:
	_history_window = preload("res://prefab/history_window.gd").new()
	add_child(_history_window)
	_history_window.copy_requested.connect(_on_history_copy)
	_history_window.recover_requested.connect(_on_history_recover)
	_history_window.clear_requested.connect(_on_history_clear)
	_history_window.export_requested.connect(_on_history_export)

func _build_pet_menu() -> void:
	_pet_menu = PopupMenu.new()
	add_child(_pet_menu)
	_pet_menu.add_item("Settings…", MENU_SETTINGS)
	_pet_menu.add_item("History…", MENU_HISTORY)
	_pet_menu.add_item("Mute speech", MENU_MUTE)
	_pet_menu.add_item("Reset position", MENU_RESET_POSITION)
	_pet_menu.add_check_item("Always on top", MENU_ALWAYS_ON_TOP)
	_pet_menu.set_item_checked(_pet_menu.get_item_index(MENU_ALWAYS_ON_TOP), get_window().always_on_top)
	_pet_menu.add_check_item("Hide from taskbar", MENU_HIDE_FROM_TASKBAR)
	_pet_menu.add_separator()
	_pet_menu.add_item("About DORF…", MENU_ABOUT)
	_pet_menu.add_item("Quit", MENU_QUIT)
	_pet_menu.id_pressed.connect(_on_pet_menu_id_pressed)

func _build_badge() -> void:
	_new_reply_badge = Label.new()
	_new_reply_badge.text = "!"
	_new_reply_badge.position = Vector2(208, 8)
	_new_reply_badge.add_theme_font_size_override("font_size", 24)
	_new_reply_badge.add_theme_color_override("font_color", Color(1.0, 0.85, 0.35, 1.0))
	_new_reply_badge.add_theme_color_override("font_outline_color", Color(0.12, 0.16, 0.13, 1.0))
	_new_reply_badge.add_theme_constant_override("outline_size", 5)
	_new_reply_badge.mouse_filter = Control.MOUSE_FILTER_IGNORE
	_new_reply_badge.visible = false
	add_child(_new_reply_badge)

func _default_capabilities() -> Dictionary:
	return {
		"request_cancel": false,
		"unified_stages": false,
		"stage_timestamps": false,
		"tts_on_demand": false,
		"links": false,
		"desktop_followup": false,
		"desktop_quick_checks": false,
		"max_prompt_chars": 4000,
		"followup_question_max_chars": 1000,
		"followup_answer_max_chars": 4000,
		"pet_checks": [
			{"id": "service health", "label": "Service health"},
			{"id": "gpu load", "label": "GPU load"},
		],
		"api_version": "",
		"git_sha": "",
	}

func _truthy(value: Variant) -> bool:
	if value is bool:
		return value
	if value is int or value is float:
		return float(value) != 0.0
	if value is String:
		return (value as String).to_lower() in ["true", "1", "yes", "on"]
	return false

func _cap_flag(sources: Array, keys: Array) -> bool:
	for key in keys:
		for source in sources:
			if source is Dictionary and (source as Dictionary).has(key):
				return _truthy((source as Dictionary)[key])
	return false

func _parse_capabilities(root: Dictionary) -> Dictionary:
	var caps := _default_capabilities()
	var sources: Array = []
	for key in ["capabilities", "features"]:
		if root.get(key) is Dictionary:
			sources.append(root[key])
	sources.append(root)
	caps["request_cancel"] = _cap_flag(sources, ["request_cancel", "cancel"])
	caps["unified_stages"] = _cap_flag(sources, ["unified_stages", "request_state", "unified_request_state"])
	caps["stage_timestamps"] = _cap_flag(sources, ["stage_timestamps", "timestamps"]) or caps["unified_stages"]
	caps["tts_on_demand"] = _cap_flag(sources, ["tts_on_demand", "speech_on_demand", "desktop_speech_on_demand"])
	caps["links"] = _cap_flag(sources, ["links", "result_links", "response_links", "tool_links", "mobile_links"])
	caps["desktop_followup"] = _cap_flag(sources, [
		"desktop_followup_context", "desktop_followup", "desktop_follow_up",
		"desktop_context", "followup_context", "follow_up_context",
	])
	caps["desktop_quick_checks"] = _cap_flag(sources, [
		"desktop_quick_checks", "desktop_quick_check", "desktop_checks", "quick_checks",
	])
	var limits: Dictionary = root.get("limits") if root.get("limits") is Dictionary else {}
	for limit_key in ["max_prompt_chars", "followup_question_max_chars", "followup_answer_max_chars"]:
		var raw: Variant = limits.get(limit_key)
		if raw == null:
			for source in sources:
				if source is Dictionary and (source as Dictionary).has(limit_key):
					raw = (source as Dictionary)[limit_key]
					break
		if (raw is int or raw is float) and int(raw) > 0:
			caps[limit_key] = int(raw)
	var check_sources: Array = [root]
	check_sources.append_array(sources)
	for source in check_sources:
		if not source is Dictionary:
			continue
		var raw_checks: Variant = (source as Dictionary).get("pet_checks")
		if raw_checks == null:
			raw_checks = (source as Dictionary).get("checks")
		if raw_checks == null:
			raw_checks = (source as Dictionary).get("quick_checks")
		if raw_checks is Array and not (raw_checks as Array).is_empty():
			var parsed: Array = []
			for item in raw_checks:
				if item is Dictionary:
					var id := str(item.get("id", "")).strip_edges().to_lower()
					var label := str(item.get("label", id)).strip_edges()
					if not id.is_empty():
						parsed.append({"id": id, "label": label if not label.is_empty() else id})
				elif item is String and not (item as String).strip_edges().is_empty():
					var label := (item as String).strip_edges()
					parsed.append({"id": label.to_lower(), "label": label})
			if not parsed.is_empty():
				caps["pet_checks"] = parsed
				break
	caps["api_version"] = str(root.get("api_version", root.get("version", "")))
	caps["git_sha"] = str(root.get("git_sha", ""))
	return caps

func _discover_capabilities() -> void:
	var endpoint := fastapi_endpoint
	var token := api_token
	if not await _wait_http_ready(_cap_http, 3.0):
		return
	if endpoint != fastapi_endpoint:
		return
	_cap_http.timeout = 5.0
	var resp := await _cap_http.async_request(endpoint + "/api/capabilities", _headers_for(token))
	if endpoint != fastapi_endpoint:
		return
	var body: Variant = null
	if resp.success() and resp.status_ok():
		body = resp.body_as_json()
	elif resp.success() and resp.status in [404, 405]:
		if not await _wait_http_ready(_cap_http, 2.0):
			return
		if endpoint != fastapi_endpoint:
			return
		_cap_http.timeout = 5.0
		var version_resp := await _cap_http.async_request(endpoint + "/api/version", _headers_for(token))
		if version_resp.success() and version_resp.status_ok():
			body = version_resp.body_as_json()
	if endpoint != fastapi_endpoint:
		return
	if body is Dictionary:
		_capabilities = _parse_capabilities(body)
	else:
		_capabilities = _default_capabilities()
	_caps_loaded = true
	if not str(_capabilities.get("api_version", "")).is_empty():
		_server_version = str(_capabilities["api_version"])
	if not str(_capabilities.get("git_sha", "")).is_empty():
		_server_git_sha = str(_capabilities["git_sha"])
	_apply_capabilities_ui()

func _apply_capabilities_ui() -> void:
	if prompt_window == null:
		return
	var max_chars := int(_capabilities.get("max_prompt_chars", 4000))
	prompt_window.set_max_prompt_chars(max_chars)
	var checks: Variant = _capabilities.get("pet_checks")
	if checks is Array:
		prompt_window.set_quick_checks(checks)
	prompt_window.set_follow_up_supported(bool(_capabilities.get("desktop_followup", false)))
	_update_request_controls()
	_update_audio_controls()
	_update_settings_details()

func _load_connection_settings(apply_env: bool) -> void:
	_settings_url = ""
	_server_tokens = {}
	_auto_open = false
	_notifications_enabled = false
	var cfg := ConfigFile.new()
	if cfg.load(settings_path) == OK:
		_settings_url = str(cfg.get_value("connection", "url", "")).strip_edges().trim_suffix("/")
		var tokens: Variant = cfg.get_value("connection", "tokens", {})
		if tokens is Dictionary:
			_server_tokens = (tokens as Dictionary).duplicate(true)
		_auto_open = bool(cfg.get_value("preferences", "auto_open", false))
		_notifications_enabled = bool(cfg.get_value("preferences", "desktop_notifications", false))
	var env_url := OS.get_environment("DORF_API_URL").strip_edges()
	var env_token_present := OS.has_environment("DORF_API_TOKEN")
	var env_token := OS.get_environment("DORF_API_TOKEN")
	if apply_env and not env_url.is_empty():
		fastapi_endpoint = env_url.trim_suffix("/")
		api_token = env_token if env_token_present else str(_server_tokens.get(fastapi_endpoint, ""))
	elif not _settings_url.is_empty() and (apply_env or not env_url.is_empty()):
		fastapi_endpoint = _settings_url
		api_token = str(_server_tokens.get(_settings_url, ""))
	elif apply_env:
		fastapi_endpoint = "http://localhost:8100"
		api_token = env_token if env_token_present else str(_server_tokens.get(fastapi_endpoint, ""))
	else:
		fastapi_endpoint = _settings_url if not _settings_url.is_empty() else "http://localhost:8100"
		api_token = str(_server_tokens.get(fastapi_endpoint, ""))

func _save_connection_settings(url: String, token: String, auto_open: bool, notifications: Variant = null) -> void:
	_settings_url = url.strip_edges().trim_suffix("/")
	_server_tokens[_settings_url] = token
	_auto_open = auto_open
	if notifications is bool:
		_notifications_enabled = notifications
	var cfg := ConfigFile.new()
	cfg.load(settings_path)
	cfg.set_value("connection", "url", _settings_url)
	cfg.set_value("connection", "tokens", _server_tokens)
	cfg.set_value("preferences", "auto_open", _auto_open)
	cfg.set_value("preferences", "desktop_notifications", _notifications_enabled)
	var dir_path := settings_path.get_base_dir()
	if not dir_path.is_empty():
		DirAccess.make_dir_recursive_absolute(ProjectSettings.globalize_path(dir_path))
	var err := cfg.save(settings_path)
	if err != OK:
		push_warning("Couldn't save connection settings to %s (%s)." % [settings_path, error_string(err)])

func _valid_memory_session(value: String) -> bool:
	var regex := RegEx.new()
	if value.is_empty() or value.length() > 128:
		return false
	if value.contains("\n") or value.contains("\r"):
		return false
	return regex.compile(SESSION_ID_PATTERN) == OK and regex.search(value) != null

func _resolve_memory_path() -> String:
	var override_path := OS.get_environment(MEMORY_PATH_ENV)
	if not override_path.is_empty():
		return override_path
	return DEFAULT_MEMORY_PATH

func _load_memory_session() -> void:
	memory_path = _resolve_memory_path()
	var cfg := ConfigFile.new()
	if cfg.load(memory_path) == OK:
		var saved: Variant = cfg.get_value("memory", "session_id", "")
		if saved is String and _valid_memory_session(saved):
			_memory_session_id = saved
			return
	_memory_session_id = Crypto.new().generate_random_bytes(16).hex_encode()
	cfg.set_value("memory", "session_id", _memory_session_id)
	var dir_path := memory_path.get_base_dir()
	if not dir_path.is_empty():
		DirAccess.make_dir_recursive_absolute(ProjectSettings.globalize_path(dir_path))
	var err := cfg.save(memory_path)
	if err != OK:
		push_warning("Couldn't save memory session to %s (%s)." % [memory_path, error_string(err)])

func _headers_for(token: String) -> PackedStringArray:
	var headers := PackedStringArray(["Content-Type: application/json"])
	if not token.is_empty():
		headers.append("X-Dorf-Token: " + token)
	return headers

func _api_headers() -> PackedStringArray:
	return _headers_for(api_token)

func _wait_http_ready(node: AwaitableHTTPRequest, timeout_s := 2.0) -> bool:
	# The addon rejects overlapping requests on the same node (ERR_BUSY);
	# wait briefly instead of failing the user's send.
	var deadline := Time.get_ticks_msec() + int(timeout_s * 1000.0)
	while node.is_requesting:
		if Time.get_ticks_msec() >= deadline:
			return false
		await get_tree().process_frame
	return true

func _retry_after(resp: HTTPResult) -> float:
	if not resp.success():
		return 0.0
	var raw := str(resp.headers.get("retry-after", "")).strip_edges()
	if raw.is_valid_float() or raw.is_valid_int():
		return maxf(0.0, float(raw))
	return 0.0

func _poll_state() -> void:
	# The poll just skips a tick when its own node is busy.
	if state_http.is_requesting:
		return
	var resp := await state_http.async_request(
		fastapi_endpoint + "/api/avatar_state", _api_headers()
	)
	var valid := false
	if resp.success() and resp.status_ok():
		var body: Variant = resp.body_as_json()
		if body is Dictionary and body.get("state") is String:
			current_state = body["state"]
			valid = true
	if valid:
		_state_failures = 0
		_state_poll_interval = STATE_POLL_S
		if _connection_offline:
			_update_connection_status("Connected", false)
	else:
		_state_failures += 1
		var retry_after := _retry_after(resp)
		var next := minf(_state_poll_interval * 2.0, STATE_BACKOFF_MAX_S)
		if retry_after > 0.0:
			next = maxf(next, retry_after)
		_state_poll_interval = clampf(next, STATE_POLL_S, STATE_BACKOFF_HARD_MAX_S)
		_update_connection_status("Offline — reconnecting…" if _state_failures >= 2 else "Reconnecting…", true)
		if _state_failures == 2:
			_probe_connection_health()
	time_accumulator = 0.0
	state_machine(current_state)

func _update_connection_status(text: String, offline: bool) -> void:
	_connection_offline = offline
	_connection_status = text
	if prompt_window != null and prompt_window.has_method("show_connection_status"):
		prompt_window.show_connection_status(text, offline)

func _probe_connection_health() -> void:
	if _health_probe_in_flight:
		return
	_health_probe_in_flight = true
	var endpoint := fastapi_endpoint
	var token := api_token
	var result: Dictionary = await _probe_health(endpoint, token)
	_health_probe_in_flight = false
	if endpoint != fastapi_endpoint:
		return
	if bool(result.get("ok", false)):
		_state_failures = 0
		_state_poll_interval = STATE_POLL_S
		_update_connection_status("Connected", false)
	else:
		_update_connection_status("Offline — retrying", true)

func _probe_health(endpoint: String, token: String) -> Dictionary:
	var base := endpoint.strip_edges().trim_suffix("/")
	if base.is_empty():
		return {"ok": false, "summary": "Enter a full server URL."}
	if not await _wait_http_ready(_probe_http, 5.0):
		return {"ok": false, "summary": "Connection test is busy. Try again."}
	_probe_http.timeout = 5.0
	var resp := await _probe_http.async_request(base + "/api/health", _headers_for(token))
	if not resp.success():
		return {"ok": false, "summary": "Couldn’t reach %s. Check the URL and server status." % base}
	var body: Variant = resp.body_as_json()
	if resp.status_ok() and body is Dictionary:
		var status := str(body.get("status", "unknown"))
		var redis_value := str(body.get("redis", ""))
		var version_value := str(body.get("version", body.get("api_version", "")))
		var sha := str(body.get("git_sha", ""))
		if not version_value.is_empty():
			_server_version = version_value
		if not sha.is_empty():
			_server_git_sha = sha
		var summary := "Connected · status %s" % status
		if not version_value.is_empty():
			summary = "Connected · API %s · status %s" % [version_value, status]
		if not redis_value.is_empty():
			summary += " · Redis %s" % redis_value
		if not sha.is_empty():
			summary += " · %s" % sha.substr(0, 7)
		var components: Variant = body.get("components")
		if components is Dictionary:
			var workers: Variant = components.get("workers")
			if workers is Dictionary:
				var worker_status := str(workers.get("status", ""))
				if not worker_status.is_empty():
					summary += " · workers %s" % worker_status
		return {
			"ok": status in ["ok", "degraded"],
			"summary": summary,
			"version": version_value,
			"git_sha": sha,
			"status": status,
		}
	var detail := _http_error_detail(resp)
	var message := "Health check failed (HTTP %d)" % resp.status
	if not detail.is_empty():
		message += ": " + detail
	return {"ok": false, "summary": message}

func _base_animation_for_state(state: String) -> StringName:
	match state:
		"idle":
			return &"idle"
		"thinking":
			return &"thinking"
		"talking":
			return &"talking"
		"drawing":
			return &"drawing"
		_:
			return &"idle"

func state_machine(state: String) -> void:
	if _tts_player.playing:
		state = "talking"
	elif _request_in_progress:
		state = "thinking"
	if _drag_active or _reaction_active:
		return
	if dorf == null or dorf.sprite_frames == null:
		return
	var animation := _base_animation_for_state(state)
	if not dorf.sprite_frames.has_animation(animation):
		animation = &"idle"
	if dorf.animation != animation or not dorf.is_playing():
		dorf.play(animation)

func _process(delta: float) -> void:
	time_accumulator += delta
	if time_accumulator >= _state_poll_interval:
		time_accumulator = 0.0
		_poll_state()
	_summon_check_accum += delta
	if _summon_check_accum >= 0.5:
		_summon_check_accum = 0.0
		_check_summon_request()
	if _unseen_reply and _new_reply_badge != null:
		_pulse_time += delta
		_new_reply_badge.modulate.a = 0.55 + 0.45 * absf(sin(_pulse_time * 3.0))

func connect_signals() -> void:
	EventBus.input_window_send.connect(_on_input_window_send)
	EventBus.input_window_retry.connect(_on_input_window_retry)
	EventBus.dorf_clicked.connect(dorf_clicked)
	EventBus.pet_menu_requested.connect(_on_pet_menu_requested)
	EventBus.pet_drag_started.connect(_on_pet_drag_started)
	EventBus.pet_drag_finished.connect(_on_pet_drag_finished)
	EventBus.pet_hover_changed.connect(_on_pet_hover_changed)
	prompt_window.audio_mute_toggled.connect(_set_audio_muted)
	prompt_window.audio_stop_requested.connect(_stop_answer_audio)
	prompt_window.audio_replay_requested.connect(_replay_answer_audio)
	prompt_window.audio_volume_changed.connect(_set_audio_volume)
	prompt_window.request_pause_requested.connect(_on_request_pause_requested)
	prompt_window.request_cancel_requested.connect(_on_request_cancel_requested)
	prompt_window.connection_retry_requested.connect(_on_connection_retry_requested)
	prompt_window.follow_up_requested.connect(_on_follow_up_requested)
	prompt_window.reference_removed.connect(_on_reference_removed)
	prompt_window.quick_check_requested.connect(_on_quick_check_requested)
	prompt_window.history_requested.connect(_on_history_requested)
	prompt_window.settings_requested.connect(_on_settings_requested)
	prompt_window.link_open_requested.connect(_open_link)
	prompt_window.visibility_changed.connect(_on_prompt_visibility_changed)

func _show_send_error(message: String, retryable: bool) -> void:
	_request_in_progress = false
	_wait_active = false
	_paused = false
	if not retryable:
		_request_key = ""
		_response_id = ""
		_clear_request_record()
	else:
		_persist_request_record()
	prompt_window.show_error(message, retryable)
	_update_request_controls()
	_update_audio_controls()

func _on_input_window_send(query: String) -> void:
	_start_send(query, "")

func _on_quick_check_requested(check_id: String, label: String) -> void:
	if _request_in_progress:
		return
	var canonical := check_id if bool(_capabilities.get("desktop_quick_checks", false)) else ""
	_start_send(label, canonical)

func _start_send(query: String, quick_check_id: String) -> void:
	if _request_in_progress or query.strip_edges().is_empty():
		return
	_wait_token += 1
	_paused = false
	_request_in_progress = true
	_wait_active = true
	_submitted_prompt = query
	_quick_check_id = quick_check_id
	_followup_question = _followup_question if bool(_capabilities.get("desktop_followup", false)) else ""
	if _followup_question.is_empty():
		_followup_answer = ""
	prompt_window.record_prompt(query)
	_request_key = Crypto.new().generate_random_bytes(16).hex_encode()
	_response_id = ""
	_retry_deadline_ms = Time.get_ticks_msec() + REQUEST_RETRY_WINDOW_MS
	_retry_deadline_wall_ms = int(Time.get_unix_time_from_system() * 1000.0) + REQUEST_RETRY_WINDOW_MS
	_tts_fetch_seq += 1
	_answer_audio_id = ""
	_tts_loading = false
	_speech_needs_request = false
	_play_when_ready = not _audio_muted
	_tts_player.stop()
	_tts_player.stream = null
	_clear_badge()
	_persist_request_record()
	_update_request_controls()
	_update_audio_controls()
	_run_prompt_request(_wait_token)

func _build_payload(query: String, quick_check_id: String) -> Dictionary:
	var payload := {"query": query}
	if not _memory_session_id.is_empty():
		payload["session_id"] = _memory_session_id
	if not _followup_question.is_empty() and bool(_capabilities.get("desktop_followup", false)):
		var q_limit := int(_capabilities.get("followup_question_max_chars", 1000))
		var a_limit := int(_capabilities.get("followup_answer_max_chars", 4000))
		payload["context"] = {
			"question": _followup_question.substr(0, q_limit),
			"answer": _followup_answer.substr(0, a_limit),
		}
	if _audio_muted and bool(_capabilities.get("tts_on_demand", false)):
		payload["speech"] = false
	if not quick_check_id.is_empty() and bool(_capabilities.get("desktop_quick_checks", false)):
		payload["quick_check"] = quick_check_id
	return payload

func _on_input_window_retry() -> void:
	if _request_in_progress or _request_key.is_empty():
		return
	if Time.get_ticks_msec() >= _retry_deadline_ms:
		_show_send_error("The retry window expired. Choose Ask again.", false)
		return
	_paused = false
	_wait_token += 1
	_run_prompt_request(_wait_token)

func _run_prompt_request(token: int) -> void:
	_request_in_progress = true
	_wait_active = true
	_update_request_controls()
	_update_audio_controls()
	var endpoint := fastapi_endpoint
	var token_value := api_token
	var submitted_key := _request_key
	if _response_id.is_empty():
		prompt_window.show_pending("Sending prompt…", _submitted_prompt)
		_update_request_controls()
		var payload := _build_payload(_submitted_prompt, _quick_check_id)
		_submitted_speech_deferred = payload.has("speech")
		var submission := await _post_prompt_request("process_query", payload, submitted_key, endpoint, token_value)
		if _request_key != submitted_key:
			return
		if submission.success() and submission.status_ok():
			var accepted: Variant = submission.body_as_json()
			if accepted is Dictionary and accepted.get("unique_id") is String and not (accepted["unique_id"] as String).is_empty():
				_response_id = accepted["unique_id"]
				_persist_request_record()
				if token != _wait_token or _paused:
					if _paused and _request_key == submitted_key:
						prompt_window.show_paused("Waiting paused. Check for the reply or cancel the request.", true)
						_update_request_controls()
						_update_audio_controls()
					return
			else:
				if token != _wait_token or _paused:
					return
				_show_send_error("The pet API returned an incomplete acknowledgement. Retry to recover it.", true)
				return
		else:
			if token != _wait_token or _paused:
				return
			_show_http_failure(submission)
			return
	if token != _wait_token or _paused:
		return
	prompt_window.show_pending("Waiting for reply…", _submitted_prompt)
	_update_request_controls()
	_wait_until_ms = mini(_retry_deadline_ms, Time.get_ticks_msec() + ACTIVE_WAIT_BUDGET_MS)
	await _wait_for_reply(token, endpoint, token_value)

func _format_stage_status(state: Dictionary) -> String:
	var stage := str(state.get("stage", ""))
	var label := "Working…"
	match stage:
		"queued":
			label = "Queued"
		"working":
			label = "Working…"
		"checking_services":
			label = "Checking services…"
		"checking_gpu":
			label = "Reading GPU sensors…"
		"generating":
			label = "Writing answer…"
		"ready":
			label = "Reply ready"
		"failed":
			label = "The request failed."
		"cancelled":
			label = "Request cancelled."
	if stage == "queued":
		var position: Variant = state.get("queue_position")
		var depth: Variant = state.get("queue_depth")
		if position != null and depth != null:
			label = "Queued · position %d of %d" % [int(position), int(depth)]
		elif depth != null:
			label = "Queued · %d waiting" % int(depth)
	var elapsed: Variant = state.get("elapsed_seconds")
	if elapsed != null and stage not in ["ready", "failed", "cancelled"]:
		label += " · %.1fs" % float(elapsed)
	var tts := str(state.get("tts_status", ""))
	if tts in ["tts_queued", "tts_generating"]:
		label += " · Synthesizing speech…"
	elif tts == "tts_ready":
		label += " · Speech ready"
	return label

func _show_stage_status(state: Dictionary) -> void:
	var text := _format_stage_status(state)
	if not text.is_empty() and not _paused:
		prompt_window.show_stage_text(text)

func _fetch_request_state(endpoint: String, token_value: String, request_id: String, wait_token: int) -> Dictionary:
	if not await _wait_http_ready(_status_http, 4.0):
		return {"_transient": true}
	if wait_token != _wait_token or _paused:
		return {"_aborted": true}
	_status_http.timeout = STATUS_TIMEOUT_S
	var resp := await _status_http.async_request(
		endpoint + "/api/requests/" + request_id, _headers_for(token_value)
	)
	if wait_token != _wait_token or _paused:
		return {"_aborted": true}
	if resp.success() and resp.status_ok():
		var body: Variant = resp.body_as_json()
		if body is Dictionary:
			return body
		return {"_transient": true}
	if resp.success() and resp.status == 404:
		return {"_error_status": 404}
	if resp.success() and resp.status in [405, 501]:
		return {"_unsupported": true}
	return {
		"_transient": true,
		"status": resp.status if resp.success() else 0,
		"retry_after": _retry_after(resp),
	}

func _fetch_reply_once(endpoint: String, token_value: String, timeout_s: float, wait_token: int) -> Dictionary:
	if not await _wait_http_ready(http, 6.0):
		return {"kind": "retry"}
	if wait_token != _wait_token or _paused:
		return {"kind": "aborted"}
	http.timeout = timeout_s
	var result := await http.async_request(
		endpoint + "/api/fetch_response",
		_headers_for(token_value),
		HTTPClient.METHOD_POST,
		JSON.stringify({"unique_id": _response_id})
	)
	if wait_token != _wait_token or _paused:
		return {"kind": "aborted"}
	if not result.success():
		return {"kind": "retry", "retry_after": 0.0}
	if result.status_ok():
		var reply: Variant = result.body_as_json()
		if not reply is Dictionary or not reply.get("response") is String:
			return {"kind": "incomplete"}
		var text := reply["response"] as String
		if text.strip_edges().is_empty():
			return {"kind": "empty"}
		var links: Variant = reply.get("links")
		return {
			"kind": "reply",
			"reply": reply,
			"text": text,
			"links": links if links is Array else [],
		}
	match result.status:
		504:
			return {"kind": "retry", "retry_after": _retry_after(result)}
		500, 502, 503, 429:
			return {"kind": "retry", "retry_after": _retry_after(result)}
		401, 403, 404, 409, 422:
			return {"kind": "terminal", "result": result}
		_:
			if result.status >= 500:
				return {"kind": "retry", "retry_after": _retry_after(result)}
			return {"kind": "terminal", "result": result}

func _wait_for_reply(token: int, endpoint: String, token_value: String) -> void:
	var unified := bool(_capabilities.get("unified_stages", false))
	var fallback_unified := false
	var unified_sleep := 0.6
	var fetch_backoff := 0.4
	while Time.get_ticks_msec() < _wait_until_ms:
		if token != _wait_token or _paused:
			return
		if unified and not fallback_unified:
			var state := await _fetch_request_state(endpoint, token_value, _response_id, token)
			if token != _wait_token or _paused:
				return
			if state.get("_aborted", false):
				return
			if state.has("_error_status"):
				if int(state["_error_status"]) == 404:
					_finish_failed_request("The request expired or is unknown on the server.")
					return
				await _sleep_s(0.8)
				continue
			if state.get("_unsupported", false):
				fallback_unified = true
			elif state.get("_transient", false):
				var retry_after := float(state.get("retry_after", 0.0))
				await _sleep_s(clampf(maxf(unified_sleep, retry_after), 0.4, 5.0))
				unified_sleep = minf(unified_sleep * 1.5, 3.0)
				continue
			else:
				unified_sleep = 0.6
				_last_state = state
				var stage := str(state.get("stage", ""))
				_show_stage_status(state)
				if stage == "cancelled":
					_finish_cancelled("Request cancelled.")
					return
				if stage == "failed":
					_finish_failed_request("Dorf couldn’t generate an answer. Choose Ask again to try a new request.")
					return
				if stage == "ready" or bool(state.get("result_ready", false)) or bool(state.get("result_available", false)):
					var reply_wait := await _fetch_reply_once(endpoint, token_value, 20.0, token)
					if token != _wait_token or _paused:
						return
					var wait_kind := str(reply_wait.get("kind", ""))
					if wait_kind == "reply":
						_complete_reply(reply_wait)
						return
					if wait_kind == "empty":
						_finish_failed_request("Dorf couldn’t generate an answer. Choose Ask again to try a new request.")
						return
					if wait_kind == "incomplete":
						_show_send_error("The pet API returned an incomplete reply. Retry to fetch it again.", true)
						return
					if wait_kind == "terminal":
						_show_http_failure(reply_wait["result"])
						return
					await _sleep_s(0.5)
					continue
				await _sleep_s(unified_sleep)
				continue
		var chunk := await _fetch_reply_once(endpoint, token_value, FETCH_CHUNK_TIMEOUT_S, token)
		if token != _wait_token or _paused:
			return
		var kind := str(chunk.get("kind", ""))
		if kind == "reply":
			_complete_reply(chunk)
			return
		if kind == "empty":
			_finish_failed_request("Dorf couldn’t generate an answer. Choose Ask again to try a new request.")
			return
		if kind == "incomplete":
			_show_send_error("The pet API returned an incomplete reply. Retry to fetch it again.", true)
			return
		if kind == "terminal":
			_show_http_failure(chunk["result"])
			return
		if kind == "aborted":
			return
		var delay := clampf(maxf(fetch_backoff, float(chunk.get("retry_after", 0.0))), 0.3, 8.0)
		fetch_backoff = minf(fetch_backoff * 2.0, 4.0)
		prompt_window.show_stage_text("Waiting for reply…")
		await _sleep_s(delay)
	if token != _wait_token or _paused:
		return
	if _paused:
		return
	if Time.get_ticks_msec() >= _retry_deadline_ms:
		_finish_failed_request("The retry window expired. Choose Ask again.")
		return
	_pause_local_wait("The reply is taking longer than expected. Choose Check for reply to keep waiting.")

func _pause_local_wait(message: String) -> void:
	_wait_token += 1
	_wait_active = false
	_request_in_progress = false
	_paused = true
	_persist_request_record()
	prompt_window.show_paused(message, not _response_id.is_empty())
	_update_request_controls()
	_update_audio_controls()

func _on_request_pause_requested() -> void:
	if not (_request_in_progress or _wait_active):
		return
	_pause_local_wait("Waiting paused. Check for the reply later, send a new question, or cancel the request.")

func _on_request_cancel_requested() -> void:
	if _cancel_in_progress or _response_id.is_empty():
		return
	if not bool(_capabilities.get("request_cancel", false)):
		return
	_cancel_in_progress = true
	_update_request_controls()
	prompt_window.show_stage_text("Cancelling request…")
	var id := _response_id
	var endpoint := fastapi_endpoint
	var token_value := api_token
	var resp: HTTPResult = await _post_cancel_request(endpoint, token_value, id)
	if endpoint != fastapi_endpoint:
		_cancel_in_progress = false
		return
	_cancel_in_progress = false
	if not resp.success():
		_pause_local_wait("Couldn’t cancel the request. Check for the reply or try cancelling again.")
		return
	match resp.status:
		200, 202:
			var message := "Request cancelled."
			var body: Variant = resp.body_as_json()
			if body is Dictionary and str(body.get("status", "")) == "already_cancelled":
				message = "Request was already cancelled."
			_finish_cancelled(message)
		404:
			_finish_cancelled("The request expired or is unknown on the server.")
		409:
			_wait_token += 1
			_wait_active = false
			_request_in_progress = false
			_paused = true
			_persist_request_record()
			prompt_window.show_paused("The request already finished. Choose Check for reply to fetch it.", not _response_id.is_empty())
			_update_request_controls()
			_update_audio_controls()
		_:
			var detail := _http_error_detail(resp)
			if detail.is_empty():
				detail = "Couldn’t cancel the request (HTTP %d)." % resp.status
			_pause_local_wait(detail + " You can check for the reply or try again.")

func _post_cancel_request(endpoint: String, token_value: String, request_id: String) -> HTTPResult:
	if not await _wait_http_ready(_cancel_http, 3.0):
		return HTTPResult._from_error(ERR_BUSY)
	_cancel_http.timeout = 10.0
	return await _cancel_http.async_request(
		endpoint + "/api/requests/" + request_id + "/cancel",
		_headers_for(token_value),
		HTTPClient.METHOD_POST,
		"{}"
	)

func _finish_cancelled(message: String) -> void:
	_wait_token += 1
	_wait_active = false
	_request_in_progress = false
	_paused = false
	_request_key = ""
	_response_id = ""
	_tts_fetch_seq += 1
	_answer_audio_id = ""
	_speech_needs_request = false
	_tts_loading = false
	_play_when_ready = false
	_tts_player.stop()
	_tts_player.stream = null
	_clear_request_record()
	prompt_window.show_notice(message)
	_update_request_controls()
	_update_audio_controls()

func _finish_failed_request(message: String) -> void:
	_wait_token += 1
	_wait_active = false
	_request_in_progress = false
	_paused = false
	_request_key = ""
	_response_id = ""
	_clear_request_record()
	prompt_window.show_error(message, false)
	_update_request_controls()
	_update_audio_controls()

func _complete_reply(chunk: Dictionary) -> void:
	var text := str(chunk.get("text", ""))
	var server_links: Variant = chunk.get("links", [])
	var links := _extract_links(text, server_links)
	var completed_id := _response_id
	var completed_prompt := _submitted_prompt
	_wait_token += 1
	_wait_active = false
	_request_in_progress = false
	_paused = false
	_request_key = ""
	_clear_request_record()
	_last_state = {}
	_answer_audio_id = completed_id
	_answer_text = text
	_answer_prompt = completed_prompt
	_answer_links = links
	_remember_history(completed_prompt, text, completed_id, links)
	prompt_window.show_response(text, links)
	_update_request_controls()
	if not prompt_window.visible:
		_mark_new_reply()
		_notify_reply_hidden(completed_prompt, text)
		if _auto_open:
			toggle_window()
	if _submitted_speech_deferred:
		_speech_needs_request = true
		if _audio_muted:
			_tts_loading = false
			_play_when_ready = false
			_update_audio_controls()
		else:
			_play_when_ready = true
			_fetch_deferred_speech(_answer_audio_id, _tts_fetch_seq)
	else:
		_speech_needs_request = false
		_fetch_and_play_tts(_answer_audio_id, _tts_fetch_seq)

func _fetch_deferred_speech(unique_id: String, seq: int) -> void:
	if seq != _tts_fetch_seq:
		return
	_tts_loading = true
	_update_audio_controls()
	var ok := await _request_answer_speech(unique_id)
	if seq != _tts_fetch_seq:
		return
	_tts_loading = false
	if not ok:
		_play_when_ready = false
		_update_audio_controls()
		return
	_speech_needs_request = false
	_fetch_and_play_tts(unique_id, seq)

func _extract_links(text: String, server_links: Variant) -> Array:
	var candidates: Array = []
	if server_links is Array:
		for entry in server_links:
			candidates.append(entry)
	var regex := RegEx.new()
	if regex.compile("https?://[^\\s<>\"']+") == OK:
		for match in regex.search_all(text):
			candidates.append(match.get_string())
	var links: Array = []
	var seen: Dictionary = {}
	for value in candidates:
		if not value is String:
			continue
		var url := (value as String).strip_edges()
		while not url.is_empty() and url.substr(url.length() - 1, 1) in ".,;:!?)]":
			url = url.substr(0, url.length() - 1)
		if not (url.begins_with("http://") or url.begins_with("https://")):
			continue
		var key := url.to_lower()
		if seen.has(key) or links.size() >= 5:
			continue
		seen[key] = true
		links.append(url)
	return links

func _http_error_detail(result: HTTPResult) -> String:
	var body: Variant = result.body_as_json()
	if body is Dictionary:
		var detail: Variant = body.get("detail")
		if detail is String:
			return (detail as String).strip_edges()
	return ""

func _show_http_failure(result: HTTPResult) -> void:
	if not result.success():
		_show_send_error("Couldn’t reach the pet API. Retry to resume this request.", true)
		return
	if result.status in [401, 403]:
		_show_send_error("The pet API rejected the access token. Check your API settings.", false)
		return
	if result.status == 409:
		_show_send_error("The pet API rejected this request key. Choose Ask again.", false)
		return
	if result.status == 504:
		if not _response_id.is_empty():
			_show_send_error("The reply is taking longer than expected. Retry to keep waiting.", true)
		else:
			_show_send_error("The pet API took too long to accept the prompt. Retry to recover it.", true)
		return
	if result.status == 429:
		_show_send_error("The pet API is rate limiting requests. Wait a moment and retry.", true)
		return
	if result.status >= 500:
		_show_send_error("The pet API couldn’t finish the request. Try Retry in a moment.", true)
		return
	var detail := _http_error_detail(result)
	if not detail.is_empty():
		_show_send_error(detail, false)
	else:
		_show_send_error("The pet API rejected the request (HTTP %d)." % result.status, false)

func _sleep_s(seconds: float) -> void:
	await get_tree().create_timer(seconds).timeout

func _fetch_and_play_tts(unique_id: String, seq: int) -> void:
	if seq != _tts_fetch_seq:
		return
	_tts_loading = true
	_update_audio_controls()
	var stream := await _download_answer_audio(unique_id, seq)
	if seq != _tts_fetch_seq:
		return
	_tts_loading = false
	var autoplay := _play_when_ready and not _audio_muted
	_play_when_ready = false
	if stream != null:
		_tts_player.stream = stream
		if autoplay:
			_tts_player.play()
	_update_audio_controls()

func _request_answer_speech(unique_id: String) -> bool:
	if not await _wait_http_ready(_status_http, 4.0):
		return false
	_status_http.timeout = 10.0
	var resp := await _status_http.async_request(
		fastapi_endpoint + "/api/pet/requests/" + unique_id + "/speech",
		_api_headers(),
		HTTPClient.METHOD_POST,
		"{}"
	)
	if not resp.success():
		return false
	if resp.status == 429:
		var retry_after := _retry_after(resp)
		prompt_window.show_stage_text("Audio is cooling down. Try Replay in %d seconds." % int(maxf(retry_after, 15.0)))
		return false
	if resp.status_ok():
		return true
	if resp.status in [404, 409]:
		return true
	return false

func _download_answer_audio(unique_id: String, seq: int) -> AudioStreamWAV:
	var url := fastapi_endpoint + "/api/tts/" + unique_id
	var deadline_ms := Time.get_ticks_msec() + int(TTS_BUDGET_S * 1000.0)
	while Time.get_ticks_msec() < deadline_ms:
		if seq != _tts_fetch_seq:
			return null  # A newer query owns the fetch channel.
		if not await _wait_http_ready(_tts_http, 2.0):
			await _sleep_s(TTS_POLL_INTERVAL_S)
			continue
		if seq != _tts_fetch_seq:
			return null
		var resp := await _tts_http.async_request(url, _api_headers())
		if seq != _tts_fetch_seq:
			return null
		if resp.success():
			if resp.status_ok():
				return null if resp.bytes.is_empty() else AudioStreamWAV.load_from_buffer(resp.bytes)
			var state: String = resp.headers.get("x-dorf-tts-state", "")
			if state in ["failed", "unavailable"] or resp.status in [401, 403]:
				_answer_audio_id = ""
				return null
		await _sleep_s(TTS_POLL_INTERVAL_S)
	return null

func _set_audio_muted(muted: bool) -> void:
	_audio_muted = muted
	if muted:
		_stop_answer_audio()
	else:
		_update_audio_controls()

func _set_audio_volume(value: float) -> void:
	_audio_volume = clampf(value, 0.0, 1.0)
	if _tts_player != null:
		_tts_player.volume_db = linear_to_db(maxf(_audio_volume, 0.001))

func _stop_answer_audio() -> void:
	_play_when_ready = false
	_tts_player.stop()
	_update_audio_controls()

func _replay_answer_audio() -> void:
	if _audio_muted or _tts_loading or _request_in_progress or _answer_audio_id.is_empty():
		return
	if _tts_player.stream == null:
		var id := _answer_audio_id
		var seq := _tts_fetch_seq
		if _speech_needs_request:
			_play_when_ready = true
			_tts_loading = true
			_update_audio_controls()
			var ok := await _request_answer_speech(id)
			if not ok:
				if seq == _tts_fetch_seq:
					_tts_loading = false
					_play_when_ready = false
					_update_audio_controls()
				return
			_speech_needs_request = false
			_tts_loading = false
			if _audio_muted or seq != _tts_fetch_seq:
				_update_audio_controls()
				return
		_play_when_ready = true
		_fetch_and_play_tts(id, seq)
	else:
		_tts_player.play()
		_update_audio_controls()

func _update_audio_controls() -> void:
	var pending := _play_when_ready and (_tts_loading or _request_in_progress)
	prompt_window.show_audio_controls(
		_audio_muted,
		_tts_player.playing or pending,
		not _audio_muted and not _tts_loading and not _request_in_progress and not _answer_audio_id.is_empty(),
	)
	state_machine(current_state)

func _update_request_controls() -> void:
	if prompt_window == null:
		return
	var in_progress := _request_in_progress and not _paused
	prompt_window.set_request_controls(
		in_progress,
		not _response_id.is_empty(),
		_paused,
		bool(_capabilities.get("request_cancel", false)),
		_cancel_in_progress
	)

func _post_prompt_request(endpoint: String, payload: Dictionary, retry_key := "", base_url := "", token_value := "") -> HTTPResult:
	if base_url.is_empty():
		base_url = fastapi_endpoint
	if token_value.is_empty() and api_token.is_empty():
		token_value = api_token
	elif base_url == fastapi_endpoint and token_value.is_empty():
		token_value = api_token
	var json_data := JSON.stringify(payload)
	var headers := _headers_for(token_value)
	var submitting := not retry_key.is_empty()
	if submitting:
		headers.append("Idempotency-Key: " + retry_key)
	var retry_statuses := [502, 503, 504] if submitting else [502, 503]
	var result := HTTPResult._from_error(ERR_BUSY)
	for attempt in range(2):
		if not await _wait_http_ready(http, 6.0):
			return result
		http.timeout = 10.0 if submitting else 135.0
		result = await http.async_request(
			base_url + "/api/" + endpoint,
			headers,
			HTTPClient.METHOD_POST,
			json_data
		)
		if result.success() and result.status not in retry_statuses:
			break
		var retry_after := _retry_after(result)
		if attempt == 0:
			await _sleep_s(clampf(maxf(0.5, retry_after), 0.5, 5.0))
	return result

# ---- per-server request recovery ----

func _load_request_record() -> void:
	var cfg := ConfigFile.new()
	if cfg.load(request_path) != OK:
		return
	var records: Variant = cfg.get_value("requests", "records", {})
	if not records is Dictionary:
		return
	var record: Variant = (records as Dictionary).get(fastapi_endpoint)
	if not record is Dictionary:
		return
	var data: Dictionary = record
	var deadline_wall := int(data.get("deadline_unix_ms", 0))
	var now_ms := int(Time.get_unix_time_from_system() * 1000.0)
	if deadline_wall <= now_ms:
		_remove_request_record_for(fastapi_endpoint)
		return
	var saved_prompt := str(data.get("prompt", ""))
	var saved_key := str(data.get("request_key", ""))
	if saved_prompt.is_empty() or saved_key.is_empty():
		return
	_submitted_prompt = saved_prompt
	_request_key = saved_key
	_response_id = str(data.get("response_id", ""))
	_retry_deadline_wall_ms = deadline_wall
	_retry_deadline_ms = Time.get_ticks_msec() + maxi(0, deadline_wall - now_ms)
	_retryable = false
	_paused = true
	_request_in_progress = false
	_wait_active = false
	prompt_window.show_paused("Previous request still waiting. Choose Check for reply or cancel it.", not _response_id.is_empty())
	_update_request_controls()

func _persist_request_record() -> void:
	if _request_key.is_empty() or _submitted_prompt.is_empty():
		return
	if _retry_deadline_wall_ms <= 0:
		_retry_deadline_wall_ms = int(Time.get_unix_time_from_system() * 1000.0) + REQUEST_RETRY_WINDOW_MS
	var cfg := ConfigFile.new()
	cfg.load(request_path)
	var records: Variant = cfg.get_value("requests", "records", {})
	if not records is Dictionary:
		records = {}
	(records as Dictionary)[fastapi_endpoint] = {
		"prompt": _submitted_prompt,
		"request_key": _request_key,
		"response_id": _response_id,
		"deadline_unix_ms": _retry_deadline_wall_ms,
	}
	cfg.set_value("requests", "records", records)
	_save_config(cfg, request_path)

func _clear_request_record() -> void:
	_remove_request_record_for(fastapi_endpoint)

func _remove_request_record_for(url: String) -> void:
	var cfg := ConfigFile.new()
	if cfg.load(request_path) != OK:
		return
	var records: Variant = cfg.get_value("requests", "records", {})
	if not records is Dictionary or not (records as Dictionary).has(url):
		return
	(records as Dictionary).erase(url)
	cfg.set_value("requests", "records", records)
	_save_config(cfg, request_path)

func _save_config(cfg: ConfigFile, path: String) -> void:
	var dir_path := path.get_base_dir()
	if not dir_path.is_empty():
		DirAccess.make_dir_recursive_absolute(ProjectSettings.globalize_path(dir_path))
	var err := cfg.save(path)
	if err != OK:
		push_warning("Couldn't save %s (%s)." % [path, error_string(err)])

# ---- transcript/history ----

func _history_section() -> String:
	return "server_" + fastapi_endpoint.md5_text()

func _load_history_for_server() -> void:
	_history = []
	var cfg := ConfigFile.new()
	if cfg.load(history_path) == OK:
		var section := _history_section()
		if cfg.has_section(section):
			var entries: Variant = cfg.get_value(section, "entries", [])
			if entries is Array:
				for entry in entries:
					if entry is Dictionary:
						_history.append((entry as Dictionary).duplicate(true))
	while _history.size() > HISTORY_LIMIT:
		_history.pop_back()
	if _history_window != null and _history_window.visible:
		_history_window.set_entries(_history)

func _save_history() -> void:
	var cfg := ConfigFile.new()
	cfg.load(history_path)
	var section := _history_section()
	cfg.set_value(section, "url", fastapi_endpoint)
	cfg.set_value(section, "entries", _history)
	_save_config(cfg, history_path)

func _remember_history(prompt: String, text: String, id: String, links: Array) -> void:
	_history.push_front({
		"prompt": prompt,
		"text": text,
		"id": id,
		"links": links.duplicate(),
		"time": int(Time.get_unix_time_from_system()),
	})
	while _history.size() > HISTORY_LIMIT:
		_history.pop_back()
	_save_history()
	if _history_window != null and _history_window.visible:
		_history_window.set_entries(_history)

func _on_history_requested() -> void:
	if _history_window == null:
		return
	_history_window.show_history(_history, fastapi_endpoint)

func _on_history_copy(index: int) -> void:
	if index < 0 or index >= _history.size():
		return
	DisplayServer.clipboard_set(str(_history[index].get("text", "")))
	if _history_window != null:
		_history_window.summary_label.text = "Copied reply."

func _on_history_clear() -> void:
	_history = []
	_save_history()
	if _history_window != null:
		_history_window.set_entries([])
		_history_window.summary_label.text = "History cleared for this server."

func _on_history_export() -> void:
	var target := ""
	if not history_path.is_empty():
		var dir_path := ProjectSettings.globalize_path(history_path).get_base_dir()
		target = dir_path.path_join("dorf_history_export.json")
	else:
		target = ProjectSettings.globalize_path("user://dorf_history_export.json")
	var file := FileAccess.open(target, FileAccess.WRITE)
	if file == null:
		if _history_window != null:
			_history_window.summary_label.text = "Couldn't write export file."
		return
	file.store_string(JSON.stringify({"server": fastapi_endpoint, "entries": _history}, "\t"))
	file.close()
	last_export_path = target
	if _history_window != null:
		_history_window.summary_label.text = "Exported to " + target

func _on_history_recover(index: int) -> void:
	if index < 0 or index >= _history.size() or _request_in_progress:
		return
	var entry: Dictionary = _history[index]
	var id := str(entry.get("id", ""))
	if id.is_empty():
		return
	if not await _wait_http_ready(http, 3.0):
		return
	http.timeout = 5.0
	var resp := await http.async_request(
		fastapi_endpoint + "/api/fetch_response",
		_api_headers(),
		HTTPClient.METHOD_POST,
		JSON.stringify({"unique_id": id})
	)
	if not resp.success() or not resp.status_ok():
		if _history_window != null:
			_history_window.summary_label.text = "The reply is no longer available on the server."
		return
	var reply: Variant = resp.body_as_json()
	if not reply is Dictionary or not reply.get("response") is String:
		if _history_window != null:
			_history_window.summary_label.text = "The server returned an incomplete reply."
		return
	var text := reply["response"] as String
	if text.strip_edges().is_empty():
		if _history_window != null:
			_history_window.summary_label.text = "The reply is no longer available on the server."
		return
	var links := _extract_links(text, reply.get("links", []))
	entry["text"] = text
	entry["links"] = links
	_history[index] = entry
	_save_history()
	var was_current := str(entry.get("prompt", "")) == _answer_prompt and _answer_text != ""
	if was_current:
		_answer_text = text
		_answer_links = links
		prompt_window.show_response(text, links)
	if _history_window != null:
		_history_window.set_entries(_history)
		_history_window.summary_label.text = "Recovered reply from the server."

# ---- follow-up / links ----

func _on_follow_up_requested() -> void:
	if not bool(_capabilities.get("desktop_followup", false)) or _answer_text.strip_edges().is_empty():
		return
	var question := _answer_prompt.strip_edges()
	if question.is_empty():
		question = "Dorf’s reply"
	_followup_question = question
	_followup_answer = _answer_text
	prompt_window.set_reference(question)
	prompt_window.focus_prompt()

func _on_reference_removed() -> void:
	_followup_question = ""
	_followup_answer = ""
	prompt_window.clear_reference()

func _open_link(url: String) -> void:
	if url.begins_with("http://") or url.begins_with("https://"):
		OS.shell_open(url)

# ---- settings / connection ----

func _on_settings_requested() -> void:
	if _settings_window == null:
		return
	_update_settings_details()
	_settings_window.show_settings(
		fastapi_endpoint,
		api_token,
		_settings_details_text(),
		_auto_open,
		"Dorf Desktop %s" % APP_VERSION,
		_notifications_enabled
	)

func _on_settings_test_requested(url: String, token_value: String) -> void:
	var clean := url.strip_edges().trim_suffix("/")
	if clean.is_empty():
		_settings_window.set_feedback("Enter a full server URL.", true)
		return
	_settings_window.show_testing()
	var result: Dictionary = await _probe_health(clean, token_value)
	_settings_window.finish_test(str(result.get("summary", "")), bool(result.get("ok", false)))
	if bool(result.get("ok", false)) and clean == fastapi_endpoint:
		_update_connection_status("Connected", false)
		_update_settings_details()

func _on_settings_saved(url: String, token_value: String, auto_open: bool, notifications: Variant = null) -> void:
	var clean := url.strip_edges().trim_suffix("/")
	if clean.is_empty():
		return
	_save_connection_settings(clean, token_value, auto_open, notifications)
	if clean != fastapi_endpoint or token_value != api_token:
		_switch_server(clean, token_value)
	else:
		_auto_open = auto_open
	_update_settings_details()

func _switch_server(new_url: String, new_token: String) -> void:
	_wait_token += 1
	_wait_active = false
	_request_in_progress = false
	_paused = false
	_request_key = ""
	_response_id = ""
	_tts_fetch_seq += 1
	_answer_audio_id = ""
	_tts_loading = false
	_speech_needs_request = false
	_play_when_ready = false
	if _tts_player != null:
		_tts_player.stop()
		_tts_player.stream = null
	fastapi_endpoint = new_url
	api_token = new_token
	_capabilities = _default_capabilities()
	_caps_loaded = false
	_server_version = ""
	_server_git_sha = ""
	_followup_question = ""
	_followup_answer = ""
	_answer_text = ""
	_answer_prompt = ""
	_answer_links = []
	_submitted_prompt = ""
	if prompt_window != null:
		prompt_window.response.text = ""
		prompt_window.set_links([])
		prompt_window.clear_reference()
	_apply_capabilities_ui()
	_load_history_for_server()
	_paused = false
	_request_in_progress = false
	prompt_window.show_notice("")
	_load_request_record()
	_update_connection_status("Checking connection…", false)
	_discover_capabilities()
	_poll_state()
	_update_request_controls()
	_update_audio_controls()

func _on_connection_retry_requested() -> void:
	_update_connection_status("Reconnecting…", true)
	_probe_connection_health()
	_poll_state()

func _settings_details_text() -> String:
	var lines: Array[String] = []
	lines.append("Server: %s" % fastapi_endpoint)
	lines.append("Token: %s" % ("configured" if not api_token.is_empty() else "not set"))
	if not _server_version.is_empty():
		var version_line := "Server API: %s" % _server_version
		if not _server_git_sha.is_empty():
			version_line += " (%s)" % _server_git_sha.substr(0, 7)
		lines.append(version_line)
	var flags: Array[String] = []
	if bool(_capabilities.get("request_cancel", false)):
		flags.append("cancel")
	if bool(_capabilities.get("unified_stages", false)):
		flags.append("stages")
	if bool(_capabilities.get("desktop_followup", false)):
		flags.append("follow-up")
	if bool(_capabilities.get("desktop_quick_checks", false)):
		flags.append("quick checks")
	if bool(_capabilities.get("tts_on_demand", false)):
		flags.append("on-demand speech")
	if bool(_capabilities.get("links", false)):
		flags.append("links")
	lines.append("Capabilities: %s" % (", ".join(flags) if not flags.is_empty() else "local fallback"))
	lines.append("Prompt limit: %d characters" % int(_capabilities.get("max_prompt_chars", 4000)))
	if not OS.get_environment("DORF_API_URL").is_empty():
		lines.append("DORF_API_URL overrides the saved server on launch.")
	return "\n".join(lines)

func _update_settings_details() -> void:
	if _settings_window == null or not _settings_window.visible:
		return
	_settings_window.details_label.text = _settings_details_text()
	_settings_window.version_label.text = "Dorf Desktop %s" % APP_VERSION

# ---- new reply badge / auto-open ----

func _mark_new_reply() -> void:
	_unseen_reply = true
	_pulse_time = 0.0
	if _new_reply_badge != null:
		_new_reply_badge.visible = true

func _clear_badge() -> void:
	_unseen_reply = false
	if _new_reply_badge != null:
		_new_reply_badge.visible = false

func _on_prompt_visibility_changed() -> void:
	if prompt_window.visible:
		_clear_badge()
	_save_window_state()

# ---- context menu / window state / movement ----

func _on_pet_menu_requested() -> void:
	_show_pet_menu_at(DisplayServer.mouse_get_position())

func _show_pet_menu_at(mouse_pos: Vector2i) -> void:
	if _pet_menu == null:
		return
	_sync_pet_menu_checks()
	_pet_menu.position = mouse_pos
	_pet_menu.popup(Rect2i(mouse_pos, Vector2i(1, 1)))

func _sync_pet_menu_checks() -> void:
	if _pet_menu == null:
		return
	var on_top_index := _pet_menu.get_item_index(MENU_ALWAYS_ON_TOP)
	if on_top_index >= 0:
		_pet_menu.set_item_checked(on_top_index, get_window().always_on_top)
	var taskbar_index := _pet_menu.get_item_index(MENU_HIDE_FROM_TASKBAR)
	if taskbar_index >= 0:
		_pet_menu.set_item_checked(taskbar_index, _hide_from_taskbar)

func _on_pet_menu_id_pressed(id: int) -> void:
	match id:
		MENU_SETTINGS:
			_on_settings_requested()
		MENU_HISTORY:
			_on_history_requested()
		MENU_MUTE:
			_set_audio_muted(not _audio_muted)
		MENU_RESET_POSITION:
			_reset_window_position()
		MENU_ALWAYS_ON_TOP:
			var window := get_window()
			window.always_on_top = not window.always_on_top
			_pet_menu.set_item_checked(_pet_menu.get_item_index(MENU_ALWAYS_ON_TOP), window.always_on_top)
			_save_window_state()
		MENU_ABOUT:
			_on_about_requested()
		MENU_HIDE_FROM_TASKBAR:
			_hide_from_taskbar = not _hide_from_taskbar
			_apply_hide_from_taskbar()
			_sync_pet_menu_checks()
			_save_window_state()
		MENU_QUIT:
			get_tree().quit()

func _reset_window_position() -> void:
	var screen := DisplayServer.window_get_current_screen()
	var usable := DisplayServer.screen_get_usable_rect(screen)
	if usable.size.x > 0 and usable.size.y > 0:
		var size := get_window().size
		get_window().position = Vector2i(
			maxi(usable.position.x, usable.position.x + usable.size.x - size.x - 40),
			maxi(usable.position.y, usable.position.y + usable.size.y - size.y - 40),
		)
	else:
		get_window().position = Vector2i.ZERO
	_save_window_state()

func _on_pet_drag_finished() -> void:
	_drag_active = false
	if _drag_tween != null and _drag_tween.is_valid():
		_drag_tween.kill()
	if dorf != null:
		var target_scale := HOVER_PET_SCALE if _hovered else BASE_PET_SCALE
		_drag_tween = create_tween().set_parallel(true)
		_drag_tween.tween_property(dorf, "rotation_degrees", 0.0, 0.15)
		_drag_tween.tween_property(dorf, "scale", target_scale, 0.15)
		state_machine(current_state)
	_save_window_state()

func _apply_hide_from_taskbar() -> void:
	var window := get_window()
	if window != null:
		# popup_wm_hint asks the window manager to omit the window from the
		# taskbar/window list on X11, Windows and macOS; some Wayland compositors
		# may ignore it.
		window.popup_wm_hint = _hide_from_taskbar

func _load_window_state() -> void:
	var cfg := ConfigFile.new()
	if cfg.load(window_path) == OK:
		if cfg.has_section_key("window", "pet_position"):
			var pos: Variant = cfg.get_value("window", "pet_position")
			if pos is Vector2i:
				get_window().position = pos
		if cfg.has_section_key("window", "input_position"):
			var input_pos: Variant = cfg.get_value("window", "input_position")
			if input_pos is Vector2i:
				prompt_window.position = input_pos
		if cfg.get_value("window", "always_on_top", true) is bool:
			get_window().always_on_top = bool(cfg.get_value("window", "always_on_top", true))
		if cfg.get_value("window", "hide_from_taskbar", true) is bool:
			_hide_from_taskbar = bool(cfg.get_value("window", "hide_from_taskbar", true))
	_apply_hide_from_taskbar()

func _save_window_state() -> void:
	var cfg := ConfigFile.new()
	cfg.load(window_path)
	cfg.set_value("window", "pet_position", get_window().position)
	cfg.set_value("window", "input_position", prompt_window.position)
	cfg.set_value("window", "always_on_top", get_window().always_on_top)
	cfg.set_value("window", "hide_from_taskbar", _hide_from_taskbar)
	_save_config(cfg, window_path)

func _notification(what: int) -> void:
	if what == NOTIFICATION_WM_CLOSE_REQUEST or what == NOTIFICATION_EXIT_TREE:
		if is_node_ready() and is_instance_valid(prompt_window):
			prompt_window.flush_state()
		if is_node_ready():
			_save_window_state()
		if _linux_tray_pid > 0:
			OS.kill(_linux_tray_pid)
			_linux_tray_pid = -1

func toggle_window() -> void:
	var input_window = $TextInputWindow
	if input_window.visible:
		input_window.hide()
		return
	_clear_badge()
	var dorf_pos = get_window().position
	var pos = dorf_pos + Vector2i(-600, 0)
	var screen := DisplayServer.window_get_current_screen()
	var usable := DisplayServer.screen_get_usable_rect(screen)
	if usable.size.x > 0 and usable.size.y > 0:
		pos.x = clampi(pos.x, usable.position.x, maxi(usable.position.x, usable.position.x + usable.size.x - input_window.size.x))
		pos.y = clampi(pos.y, usable.position.y, maxi(usable.position.y, usable.position.y + usable.size.y - input_window.size.y))
	elif pos.x < 0:
		pos.x = 0
	input_window.position = pos
	input_window.visible = true
	input_window.focus_prompt()
	_save_window_state()

func dorf_clicked() -> void:
	_play_pet_reaction(&"happy")
	toggle_window()

# ---- pet visuals (hover / petting / drag) ----

func _play_pet_reaction(animation_name: StringName, duration := PET_REACTION_S) -> void:
	if dorf == null or dorf.sprite_frames == null:
		return
	if not dorf.sprite_frames.has_animation(animation_name):
		return
	_reaction_active = true
	if _reaction_tween != null and _reaction_tween.is_valid():
		_reaction_tween.kill()
	if _reaction_timer != null:
		_reaction_timer.start(maxf(duration, 0.05))
	dorf.play(animation_name)
	var base_scale := HOVER_PET_SCALE if _hovered else BASE_PET_SCALE
	_reaction_tween = create_tween()
	_reaction_tween.tween_property(dorf, "scale", base_scale * 1.08, 0.12)
	_reaction_tween.tween_property(dorf, "scale", base_scale, 0.18)

func _finish_pet_reaction() -> void:
	if not _reaction_active:
		return
	_reaction_active = false
	if _reaction_timer != null:
		_reaction_timer.stop()
	if _reaction_tween != null and _reaction_tween.is_valid():
		_reaction_tween.kill()
	if dorf != null and not _drag_active:
		dorf.scale = HOVER_PET_SCALE if _hovered else BASE_PET_SCALE
		state_machine(current_state)

func _on_pet_hover_changed(hovered: bool) -> void:
	_hovered = hovered
	if dorf == null or _drag_active or _reaction_active:
		return
	if _hover_tween != null and _hover_tween.is_valid():
		_hover_tween.kill()
	_hover_tween = create_tween()
	_hover_tween.tween_property(dorf, "scale", HOVER_PET_SCALE if hovered else BASE_PET_SCALE, 0.12)
	var tint := Color(1.08, 1.06, 1.02, 1.0) if hovered else Color(1, 1, 1, 1)
	_hover_tween.parallel().tween_property(dorf, "modulate", tint, 0.12)

func _on_pet_drag_started() -> void:
	_drag_active = true
	_reaction_active = false
	if _reaction_timer != null:
		_reaction_timer.stop()
	for tween in [_reaction_tween, _hover_tween]:
		if tween != null and tween.is_valid():
			tween.kill()
	if dorf == null:
		return
	dorf.play(&"dragged")
	if _drag_tween != null and _drag_tween.is_valid():
		_drag_tween.kill()
	_drag_tween = create_tween().set_parallel(true)
	_drag_tween.tween_property(dorf, "scale", DRAG_PET_SCALE, 0.12)
	_drag_tween.tween_property(dorf, "rotation_degrees", 8.0, 0.12)

# ---- desktop notifications ----

func _notify_reply_hidden(prompt: String, text: String) -> void:
	if not _notifications_enabled:
		return
	if DisplayServer.get_name() == "headless":
		return
	var body := _notification_body(prompt, text)
	if body.is_empty():
		return
	_send_desktop_notification("DORF", body)

func _notification_body(prompt: String, text: String) -> String:
	var body := _single_line(text)
	while body.contains("  "):
		body = body.replace("  ", " ")
	if body.length() > 180:
		body = body.substr(0, 177).strip_edges() + "…"
	var clean_prompt := _single_line(prompt)
	if clean_prompt.length() > 40:
		clean_prompt = clean_prompt.substr(0, 37).strip_edges() + "…"
	if body.is_empty():
		return ""
	var result := body if clean_prompt.is_empty() else "Reply to %s: %s" % [clean_prompt, body]
	if result.length() > 190:
		result = result.substr(0, 187).strip_edges() + "…"
	return result

func _single_line(value: String) -> String:
	return value.replace("\r", " ").replace("\n", " ").replace("\t", " ").strip_edges()

func _escape_applescript(value: String) -> String:
	return value.replace("\\", "\\\\").replace("\"", "\\\"")

func _escape_powershell_single(value: String) -> String:
	return value.replace("'", "''")

func _build_notification_command(title: String, body: String, platform := "") -> Dictionary:
	var target := platform if not platform.is_empty() else OS.get_name()
	var safe_title := _single_line(title)
	var safe_body := _single_line(body)
	match target:
		"Linux", "FreeBSD", "NetBSD", "OpenBSD", "BSD":
			return {
				"program": "timeout",
				"args": [
					"%ds" % NOTIFICATION_TIMEOUT_S,
					"notify-send",
					"--app-name=DORF",
					"--urgency=normal",
					safe_title,
					safe_body,
				],
			}
		"macOS":
			var script := "display notification \"%s\" with title \"%s\"" % [
				_escape_applescript(safe_body), _escape_applescript(safe_title)
			]
			return {"program": "osascript", "args": ["-e", script]}
		"Windows":
			var ps_script := (
				"Add-Type -AssemblyName System.Windows.Forms; "
				+ "Add-Type -AssemblyName System.Drawing; "
				+ "$n = New-Object System.Windows.Forms.NotifyIcon; "
				+ "$n.Icon = [System.Drawing.SystemIcons]::Information; "
				+ "$n.Visible = $true; "
				+ "$n.ShowBalloonTip(5000, '%s', '%s', [System.Windows.Forms.ToolTipIcon]::Info); "
				+ "Start-Sleep -Milliseconds 5500; $n.Dispose()"
			) % [
				_escape_powershell_single(safe_title),
				_escape_powershell_single(safe_body),
			]
			return {"program": "powershell", "args": ["-NoProfile", "-NonInteractive", "-Command", ps_script]}
	return {}

func _find_program_on_path(program: String) -> String:
	if program.is_empty():
		return ""
	if program.is_absolute_path():
		return program if FileAccess.file_exists(program) else ""
	for directory in OS.get_environment("PATH").split(":", false):
		var candidate := directory.path_join(program)
		if FileAccess.file_exists(candidate):
			return candidate
	return ""

func _send_desktop_notification(title: String, body: String) -> void:
	var command := _build_notification_command(title, body)
	if command.is_empty():
		return
	var program := str(command.get("program", ""))
	var args: Array = command.get("args", [])
	if program == "timeout":
		if _find_program_on_path(program).is_empty():
			if _find_program_on_path("notify-send").is_empty():
				return
			program = "notify-send"
			args = args.slice(2)
		elif _find_program_on_path("notify-send").is_empty():
			return
	elif _find_program_on_path(program).is_empty():
		return
	var packed := PackedStringArray()
	for item in args:
		packed.append(str(item))
	OS.create_process(program, packed)

# ---- tray / status indicator / summon fallback ----

func _build_status_indicator() -> void:
	if DisplayServer.get_name() == "headless":
		return
	if DisplayServer.has_feature(DisplayServer.FEATURE_STATUS_INDICATOR):
		_status_indicator = StatusIndicator.new()
		_status_indicator.name = "StatusIndicator"
		var icon_texture: Texture2D = load("res://icon.svg")
		if icon_texture != null:
			_status_indicator.icon = icon_texture
		_status_indicator.tooltip = "DORF desktop pet — click to toggle the prompt"
		add_child(_status_indicator)
		_status_indicator.pressed.connect(_on_status_indicator_pressed)
		return
	if OS.get_name() == "Linux":
		_maybe_start_linux_tray()

func _on_status_indicator_pressed(mouse_button: int, _mouse_position: Vector2i) -> void:
	if mouse_button == MOUSE_BUTTON_RIGHT:
		_show_pet_menu_at(DisplayServer.mouse_get_position())
	elif mouse_button == MOUSE_BUTTON_LEFT:
		toggle_window()

func _shell_quote(value: String) -> String:
	return "'" + value.replace("'", "'\\''") + "'"

func _build_linux_tray_command(summon_file := "") -> Dictionary:
	var target := summon_file if not summon_file.is_empty() else summon_path
	var absolute_target := ProjectSettings.globalize_path(target)
	return {
		"program": "yad",
		"args": [
			"--notification",
			"--image=applications-utilities",
			"--text=DORF desktop pet — click to toggle the prompt",
			"--command=touch " + _shell_quote(absolute_target),
		],
	}

func _maybe_start_linux_tray() -> void:
	if summon_path.is_empty():
		return
	if _find_program_on_path("yad").is_empty():
		return
	var command := _build_linux_tray_command()
	var args := PackedStringArray()
	for item in command.get("args", []):
		args.append(str(item))
	var pid := OS.create_process(str(command.get("program", "yad")), args)
	if pid > 0:
		_linux_tray_pid = pid

func _check_summon_request() -> void:
	if summon_path.is_empty():
		return
	if not FileAccess.file_exists(summon_path):
		return
	DirAccess.remove_absolute(ProjectSettings.globalize_path(summon_path))
	summon_prompt()

func summon_prompt() -> void:
	if prompt_window == null:
		return
	if prompt_window.visible:
		prompt_window.focus_prompt()
	else:
		toggle_window()

# ---- About / update check ----

func _on_about_requested() -> void:
	if _about_window == null:
		return
	var godot_version := str(Engine.get_version_info().get("string", ""))
	if godot_version.is_empty():
		godot_version = "4.8"
	_about_window.show_about(
		"Dorf Desktop %s" % APP_VERSION,
		godot_version,
		"Server: %s\nUpdates: manual check only; no telemetry." % fastapi_endpoint
	)

func _on_open_releases() -> void:
	_open_link("https://github.com/mcgillij/dorf/releases")

func _parse_semver(value: String) -> Array:
	var clean := value.strip_edges().trim_prefix("v").trim_prefix("V")
	if clean.is_empty():
		return []
	var core := clean.split("-", true, 1)[0].split("+", true, 1)[0]
	var parts := core.split(".", false)
	var result: Array = []
	for part in parts:
		if not part.is_valid_int():
			return []
		result.append(int(part))
	while result.size() < 3:
		result.append(0)
	return result.slice(0, 3)

func _compare_versions(left: String, right: String) -> int:
	var left_parts := _parse_semver(left)
	var right_parts := _parse_semver(right)
	if left_parts.is_empty() or right_parts.is_empty():
		return 0
	for index in range(3):
		if int(left_parts[index]) > int(right_parts[index]):
			return 1
		if int(left_parts[index]) < int(right_parts[index]):
			return -1
	return 0

func _check_for_updates() -> void:
	if _about_window == null:
		return
	_about_window.set_checking()
	var url := update_url.strip_edges()
	if not (url.begins_with("http://") or url.begins_with("https://")):
		_about_window.finish_update_check("Update URL is not configured correctly.", false)
		return
	if not await _wait_http_ready(_update_http, 3.0):
		_about_window.finish_update_check("Update check is busy. Try again.", false)
		return
	_update_http.timeout = 5.0
	var headers := PackedStringArray([
		"Accept: application/vnd.github+json",
		"User-Agent: DORF/" + APP_VERSION,
	])
	var resp := await _update_http.async_request(url, headers)
	if not resp.success():
		_about_window.finish_update_check("Offline or couldn’t reach the update server.", false)
		return
	if not resp.status_ok():
		_about_window.finish_update_check("Couldn’t check for updates (HTTP %d)." % resp.status, false)
		return
	var body: Variant = resp.body_as_json()
	if not body is Dictionary:
		_about_window.finish_update_check("Update check returned an unexpected response.", false)
		return
	var raw_tag := str((body as Dictionary).get("tag_name", (body as Dictionary).get("version", ""))).strip_edges()
	if raw_tag.is_empty():
		_about_window.finish_update_check("Update check returned no version.", false)
		return
	var latest := raw_tag.trim_prefix("v").trim_prefix("V")
	if _parse_semver(latest).is_empty():
		_about_window.finish_update_check("Update check returned an unexpected version.", false)
		return
	var comparison := _compare_versions(latest, APP_VERSION)
	if comparison > 0:
		_about_window.finish_update_check("Update available: %s (you have %s)." % [latest, APP_VERSION], true)
	elif comparison == 0:
		_about_window.finish_update_check("You’re up to date (%s)." % APP_VERSION, true)
	else:
		_about_window.finish_update_check("You’re up to date (%s; latest published is %s)." % [APP_VERSION, latest], true)
