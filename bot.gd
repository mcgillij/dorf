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

const STATE_POLL_S := 0.5
const STATE_BACKOFF_MAX_S := 8.0
const DEFAULT_MEMORY_PATH := "user://dorf_memory.cfg"
const MEMORY_PATH_ENV := "DORF_MEMORY_FILE"
const SESSION_ID_PATTERN := "^[A-Za-z0-9_-]{1,128}$"
var _state_poll_interval := STATE_POLL_S
var time_accumulator: float = 0.0
# Last known avatar state; kept on failed polls so a transient api outage
# doesn't snap the pet back to idle.
var current_state := "idle"

# Local pet speech: after a text response lands, the pet polls the api for
# the tts wav the response worker synthesized (source "godot" → pet_tts:{uid}).
const TTS_POLL_INTERVAL_S := 2.0
const TTS_BUDGET_S := 30.0  # synthesis takes seconds; give it room
const REQUEST_RETRY_WINDOW_MS := 60 * 60 * 1000

var _tts_player: AudioStreamPlayer
var _tts_http: AwaitableHTTPRequest
# A newly submitted query invalidates an older audio download.
var _tts_fetch_seq := 0
var _tts_loading := false
# Keep the ID after a transient audio timeout so Replay can retry just the WAV.
var _answer_audio_id := ""
var _play_when_ready := false
var _audio_muted := false
var _request_in_progress := false
var _submitted_prompt := ""
var _request_key := ""
var _response_id := ""
var _retry_deadline_ms := 0
var _memory_session_id := ""
var memory_path := ""

func _ready() -> void:
	# Endpoint/token come from the environment so the pet can point at a
	# remote api (exported builds no longer hardcode localhost). :8100 —
	# :8000 is taken by the godot-ai MCP server in this environment.
	fastapi_endpoint = OS.get_environment("DORF_API_URL")
	if fastapi_endpoint.is_empty():
		fastapi_endpoint = "http://localhost:8100"
	fastapi_endpoint = fastapi_endpoint.trim_suffix("/")
	api_token = OS.get_environment("DORF_API_TOKEN")
	_load_memory_session()
	# Speech player for pet queries — built in code, no scene edit needed;
	# reuse swaps .stream and plays again.
	_tts_player = AudioStreamPlayer.new()
	add_child(_tts_player)
	_tts_player.finished.connect(_update_audio_controls)
	_tts_http = AwaitableHTTPRequest.new()
	_tts_http.timeout = 5.0
	add_child(_tts_http)
	connect_signals()
	_update_audio_controls()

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

func _wait_http_ready(node: AwaitableHTTPRequest, timeout_s := 2.0) -> bool:
	# The addon rejects overlapping requests on the same node (ERR_BUSY);
	# wait briefly instead of failing the user's send.
	var deadline := Time.get_ticks_msec() + int(timeout_s * 1000.0)
	while node.is_requesting:
		if Time.get_ticks_msec() >= deadline:
			return false
		await get_tree().process_frame
	return true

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
	_state_poll_interval = STATE_POLL_S if valid else minf(_state_poll_interval * 2.0, STATE_BACKOFF_MAX_S)
	time_accumulator = 0.0
	state_machine(current_state)

func state_machine(state: String) -> void:
	if _tts_player.playing:
		state = "talking"
	elif _request_in_progress:
		state = "thinking"
	match state:
		"idle":
			dorf.play(&"idle")
		"thinking":
			dorf.play(&"thinking")
		"talking":
			dorf.play(&"talking")
		# The bot writes "drawing" (sdcog); no dedicated frames yet, so
		# thinking is the closest visual. Unknown states fall back to idle.
		"drawing":
			dorf.play(&"thinking")
		_:
			dorf.play(&"idle")

func _process(delta: float) -> void:
	time_accumulator += delta
	if time_accumulator >= _state_poll_interval:
		time_accumulator = 0.0
		_poll_state()

func connect_signals() -> void:
	EventBus.input_window_send.connect(_on_input_window_send)
	EventBus.input_window_retry.connect(_on_input_window_retry)
	EventBus.dorf_clicked.connect(dorf_clicked)
	prompt_window.audio_mute_toggled.connect(_set_audio_muted)
	prompt_window.audio_stop_requested.connect(_stop_answer_audio)
	prompt_window.audio_replay_requested.connect(_replay_answer_audio)

func _api_headers() -> PackedStringArray:
	var headers := PackedStringArray(["Content-Type: application/json"])
	if not api_token.is_empty():
		headers.append("X-Dorf-Token: " + api_token)
	return headers

func _show_send_error(message: String, retryable: bool) -> void:
	_request_in_progress = false
	if not retryable:
		_request_key = ""
	prompt_window.show_error(message, retryable)
	_update_audio_controls()

func _on_input_window_send(query: String) -> void:
	if _request_in_progress or query.strip_edges().is_empty():
		return
	_submitted_prompt = query
	prompt_window.record_prompt(query)
	_request_key = Crypto.new().generate_random_bytes(16).hex_encode()
	_response_id = ""
	_retry_deadline_ms = Time.get_ticks_msec() + REQUEST_RETRY_WINDOW_MS
	_tts_fetch_seq += 1
	_answer_audio_id = ""
	_tts_loading = false
	_play_when_ready = not _audio_muted
	_tts_player.stop()
	_tts_player.stream = null
	_run_prompt_request()

func _on_input_window_retry() -> void:
	if _request_in_progress or _request_key.is_empty():
		return
	if Time.get_ticks_msec() >= _retry_deadline_ms:
		_show_send_error("The retry window expired. Choose Ask again.", false)
		return
	_run_prompt_request()

func _run_prompt_request() -> void:
	_request_in_progress = true
	_update_audio_controls()
	if _response_id.is_empty():
		prompt_window.show_pending("Sending prompt…", _submitted_prompt)
		var payload := {"query": _submitted_prompt}
		if not _memory_session_id.is_empty():
			payload["session_id"] = _memory_session_id
		var submission := await _post_prompt_request("process_query", payload, _request_key)
		if not submission.success() or not submission.status_ok():
			_show_http_failure(submission)
			return
		var accepted: Variant = submission.body_as_json()
		if not accepted is Dictionary or not accepted.get("unique_id") is String or accepted["unique_id"].is_empty():
			_show_send_error("The pet API returned an incomplete acknowledgement. Retry to recover it.", true)
			return
		_response_id = accepted["unique_id"]

	prompt_window.show_pending("Waiting for reply…", _submitted_prompt)
	var result := await _post_prompt_request("fetch_response", {"unique_id": _response_id})
	if not result.success() or not result.status_ok():
		_show_http_failure(result)
		return
	var reply: Variant = result.body_as_json()
	if not reply is Dictionary or not reply.get("response") is String:
		_show_send_error("The pet API returned an incomplete reply. Retry to fetch it again.", true)
		return
	if reply["response"].strip_edges().is_empty():
		_show_send_error("Dorf couldn’t generate an answer. Choose Ask again to try a new request.", false)
		return

	_request_in_progress = false
	_request_key = ""
	_answer_audio_id = _response_id
	prompt_window.show_response(reply["response"])
	_fetch_and_play_tts(_answer_audio_id, _tts_fetch_seq)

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
	match result.status:
		401, 403:
			_show_send_error("The pet API rejected the access token. Check your API settings.", false)
		409:
			_show_send_error("The pet API rejected this request key. Choose Ask again.", false)
		504:
			if not _response_id.is_empty():
				_show_send_error("The reply is taking longer than expected. Retry to keep waiting.", true)
			else:
				_show_send_error("The pet API took too long to accept the prompt. Retry to recover it.", true)
		_:
			if result.status >= 500:
				_show_send_error("The pet API couldn’t finish the request. Try Retry in a moment.", true)
			else:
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

func _stop_answer_audio() -> void:
	_play_when_ready = false
	_tts_player.stop()
	_update_audio_controls()

func _replay_answer_audio() -> void:
	if _audio_muted or _tts_loading or _request_in_progress or _answer_audio_id.is_empty():
		return
	if _tts_player.stream == null:
		_play_when_ready = true
		_fetch_and_play_tts(_answer_audio_id, _tts_fetch_seq)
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

func _post_prompt_request(endpoint: String, payload: Dictionary, retry_key := "") -> HTTPResult:
	var json_data := JSON.stringify(payload)
	var headers := _api_headers()
	var submitting := not retry_key.is_empty()
	if submitting:
		headers.append("Idempotency-Key: " + retry_key)
	var retry_statuses := [502, 503, 504] if submitting else [502, 503]
	var result := HTTPResult._from_error(ERR_BUSY)
	for attempt in range(2):
		if not await _wait_http_ready(http):
			return result
		http.timeout = 10.0 if submitting else 135.0
		result = await http.async_request(
			fastapi_endpoint + "/api/" + endpoint,
			headers,
			HTTPClient.METHOD_POST,
			json_data
		)
		if result.success() and result.status not in retry_statuses:
			break
		if attempt == 0:
			await _sleep_s(0.5)
	return result

func _notification(what: int) -> void:
	if what == NOTIFICATION_WM_CLOSE_REQUEST or what == NOTIFICATION_EXIT_TREE:
		if is_node_ready() and is_instance_valid(prompt_window):
			prompt_window.flush_state()

func toggle_window() -> void:
	var input_window = $TextInputWindow
	if input_window.visible:
		input_window.hide()
		return
	var dorf_pos = get_window().position
	var pos = dorf_pos + Vector2i(-600, 0)
	# Don't spawn the window off-screen when the pet sits near the left edge.
	if pos.x < 0:
		pos.x = 0
	input_window.position = pos
	input_window.visible = true
	input_window.focus_prompt()

func dorf_clicked() -> void:
	toggle_window()
