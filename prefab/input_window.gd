extends Window

signal audio_mute_toggled(muted: bool)
signal audio_stop_requested
signal audio_replay_requested

const MAX_PROMPT_CHARS := 4000
const PROMPT_HISTORY_LIMIT := 50
const DEFAULT_STATE_PATH := "user://dorf_state.cfg"
const STATE_PATH_ENV := "DORF_STATE_FILE"
const DRAFT_SAVE_DELAY_S := 0.5
const WARNING_COLOR := Color(1.0, 0.42, 0.38, 1.0)
const HINT_ENTER_SEND := "Enter sends · Shift+Enter newline · Up/Down history"
const HINT_SHORTCUT_SEND := "Ctrl+Enter sends · Up/Down history"

@onready var text_input: TextEdit = %text_input
@onready var response: TextEdit = %response
@onready var status: Label = %RequestStatus
@onready var send_button: Button = %SendButton
@onready var retry_button: Button = %RetryButton
@onready var mute_button: Button = %MuteButton
@onready var stop_button: Button = %StopButton
@onready var replay_button: Button = %ReplayButton
@onready var char_counter: Label = %CharCounter
@onready var key_hint: Label = %KeyHint
@onready var enter_check: CheckBox = %EnterToSendCheck

var _pending := false
var _retryable := false
var _submitted_prompt := ""
var _prompt_history: Array[String] = []
var _history_index := -1
var _history_stash := ""
var _draft_timer: Timer
var _state_dirty := false
var state_path := ""
var enter_to_send := true

func _ready() -> void:
	state_path = _resolve_state_path()
	_draft_timer = Timer.new()
	_draft_timer.one_shot = true
	_draft_timer.wait_time = DRAFT_SAVE_DELAY_S
	_draft_timer.timeout.connect(save_state)
	add_child(_draft_timer)
	text_input.text_changed.connect(_on_text_changed)
	text_input.gui_input.connect(_on_text_input_gui_input)
	enter_check.toggled.connect(_on_enter_to_send_toggled)
	close_requested.connect(_on_close_requested)
	visibility_changed.connect(_on_visibility_changed)
	load_state()

func _notification(what: int) -> void:
	if what == NOTIFICATION_WM_CLOSE_REQUEST or what == NOTIFICATION_EXIT_TREE:
		if is_node_ready():
			flush_state()

func _resolve_state_path() -> String:
	var override_path := OS.get_environment(STATE_PATH_ENV)
	if not override_path.is_empty():
		return override_path
	return DEFAULT_STATE_PATH

func _resolve_current_state_path() -> String:
	if state_path.is_empty():
		state_path = _resolve_state_path()
	return state_path

func load_state() -> void:
	if _draft_timer != null:
		_draft_timer.stop()
	_history_index = -1
	_history_stash = ""
	_prompt_history.clear()
	enter_to_send = true
	text_input.text = ""
	var cfg := ConfigFile.new()
	if cfg.load(_resolve_current_state_path()) == OK:
		var draft: Variant = cfg.get_value("prompt", "draft", "")
		if draft is String:
			text_input.text = draft
		var saved_history: Variant = cfg.get_value("history", "entries", [])
		if saved_history is Array:
			for item in saved_history:
				if item is String and not (item as String).is_empty():
					_prompt_history.append(item)
			while _prompt_history.size() > PROMPT_HISTORY_LIMIT:
				_prompt_history.pop_front()
		var saved_enter: Variant = cfg.get_value("ui", "enter_to_send", true)
		if saved_enter is bool:
			enter_to_send = saved_enter
	enter_check.set_pressed_no_signal(enter_to_send)
	_state_dirty = false
	_move_caret_to_end()
	_update_controls()

func save_state() -> void:
	if _draft_timer != null:
		_draft_timer.stop()
	_state_dirty = false
	var cfg := ConfigFile.new()
	var draft := text_input.text
	# A prompt left in the box after a send is an "Ask again" convenience,
	# not an unsent draft.
	if not _submitted_prompt.is_empty() and draft == _submitted_prompt:
		draft = ""
	cfg.set_value("prompt", "draft", draft)
	var entries: Array = []
	for item in _prompt_history:
		entries.append(item)
	cfg.set_value("history", "entries", entries)
	cfg.set_value("ui", "enter_to_send", enter_to_send)
	var target_path := _resolve_current_state_path()
	var dir_path := target_path.get_base_dir()
	if not dir_path.is_empty():
		DirAccess.make_dir_recursive_absolute(ProjectSettings.globalize_path(dir_path))
	var err := cfg.save(target_path)
	if err != OK:
		push_warning("Couldn't save desktop pet state to %s (%s)." % [target_path, error_string(err)])

func flush_state() -> void:
	if _draft_timer != null:
		_draft_timer.stop()
	if _state_dirty:
		save_state()

func _mark_state_dirty() -> void:
	_state_dirty = true
	if _draft_timer != null:
		_draft_timer.start()

func _on_text_changed() -> void:
	_history_index = -1
	_history_stash = ""
	_update_controls()
	_mark_state_dirty()

func record_prompt(prompt: String) -> void:
	if prompt.strip_edges().is_empty():
		return
	_submitted_prompt = prompt
	_prompt_history.append(prompt)
	while _prompt_history.size() > PROMPT_HISTORY_LIMIT:
		_prompt_history.pop_front()
	_history_index = -1
	_history_stash = ""
	save_state()
	_update_controls()

func get_prompt_history() -> Array[String]:
	var copy: Array[String] = []
	copy.assign(_prompt_history)
	return copy

func recall_previous() -> bool:
	if _prompt_history.is_empty():
		return false
	if _history_index == -1:
		_history_stash = text_input.text
		_history_index = _prompt_history.size() - 1
	elif _history_index > 0:
		_history_index -= 1
	_set_prompt_text(_prompt_history[_history_index])
	_mark_state_dirty()
	return true

func recall_next() -> bool:
	if _history_index == -1:
		return false
	if _history_index < _prompt_history.size() - 1:
		_history_index += 1
		_set_prompt_text(_prompt_history[_history_index])
	else:
		_history_index = -1
		_set_prompt_text(_history_stash)
		_history_stash = ""
	_mark_state_dirty()
	return true

func _set_prompt_text(value: String) -> void:
	text_input.text = value
	_move_caret_to_end()
	_update_controls()

func _move_caret_to_end() -> void:
	var last_line := maxi(text_input.get_line_count() - 1, 0)
	text_input.set_caret_line(last_line)
	text_input.set_caret_column(text_input.get_line(last_line).length())
	text_input.deselect()

func _on_text_input_gui_input(event: InputEvent) -> void:
	if not (event is InputEventKey):
		return
	var key_event := event as InputEventKey
	if not key_event.pressed or key_event.echo:
		return
	if text_input.has_ime_text():
		return
	if key_event.keycode == KEY_ESCAPE:
		text_input.accept_event()
		_hide_window()
		return
	if key_event.ctrl_pressed or key_event.alt_pressed or key_event.meta_pressed or key_event.shift_pressed:
		return
	if key_event.keycode == KEY_UP:
		if text_input.get_caret_line() <= 0 and not text_input.has_selection():
			if recall_previous():
				text_input.accept_event()
		return
	if key_event.keycode == KEY_DOWN:
		if text_input.get_caret_line() >= text_input.get_line_count() - 1 and not text_input.has_selection():
			if recall_next():
				text_input.accept_event()
		return
	if key_event.keycode == KEY_ENTER or key_event.keycode == KEY_KP_ENTER:
		if not enter_to_send:
			return
		text_input.accept_event()
		_submit_prompt()

func _input(event: InputEvent) -> void:
	if not visible:
		return
	if not (event is InputEventKey):
		return
	var key_event := event as InputEventKey
	if not key_event.pressed or key_event.echo or key_event.keycode != KEY_ESCAPE:
		return
	if text_input.has_ime_text():
		return
	get_viewport().set_input_as_handled()
	_hide_window()

func _hide_window() -> void:
	flush_state()
	hide()

func _on_close_requested() -> void:
	_hide_window()

func _on_visibility_changed() -> void:
	if not visible:
		flush_state()

func focus_prompt() -> void:
	if not visible:
		show()
	if is_inside_tree():
		grab_focus()
	if text_input != null:
		text_input.grab_focus()
		text_input.call_deferred("grab_focus")

func _on_button_pressed() -> void:
	_submit_prompt()

func _submit_prompt() -> bool:
	if _pending or text_input.text.strip_edges().is_empty() or _prompt_over_limit():
		return false
	EventBus.input_window_send.emit(text_input.text)
	return true

func _prompt_over_limit() -> bool:
	return text_input.text.length() > MAX_PROMPT_CHARS

func _on_retry_pressed() -> void:
	if retry_button.visible and not retry_button.disabled:
		EventBus.input_window_retry.emit()

func _on_mute_toggled(muted: bool) -> void:
	audio_mute_toggled.emit(muted)

func _on_stop_pressed() -> void:
	audio_stop_requested.emit()

func _on_replay_pressed() -> void:
	audio_replay_requested.emit()

func _on_enter_to_send_toggled(enabled: bool) -> void:
	enter_to_send = enabled
	_update_controls()
	_mark_state_dirty()

func show_audio_controls(muted: bool, can_stop: bool, can_replay: bool) -> void:
	mute_button.set_pressed_no_signal(muted)
	mute_button.text = "Unmute" if muted else "Mute"
	stop_button.disabled = not can_stop
	replay_button.disabled = not can_replay

func show_pending(message: String, prompt: String) -> void:
	_submitted_prompt = prompt
	_pending = true
	_retryable = false
	status.text = message
	_update_controls()

func show_error(message: String, retryable: bool) -> void:
	_pending = false
	_retryable = retryable
	status.text = message
	_update_controls()

func show_response(text: String) -> void:
	_pending = false
	_retryable = false
	status.text = ""
	response.text = text
	_update_controls()

func _update_controls() -> void:
	var length := text_input.text.length()
	var over_limit := length > MAX_PROMPT_CHARS
	char_counter.text = "%d / %d" % [length, MAX_PROMPT_CHARS]
	if over_limit:
		char_counter.add_theme_color_override("font_color", WARNING_COLOR)
		char_counter.tooltip_text = "Prompt is %d characters over the %d character limit." % [length - MAX_PROMPT_CHARS, MAX_PROMPT_CHARS]
	else:
		char_counter.remove_theme_color_override("font_color")
		char_counter.tooltip_text = "Prompt character count (limit %d)." % MAX_PROMPT_CHARS
	var hint := HINT_ENTER_SEND if enter_to_send else HINT_SHORTCUT_SEND
	key_hint.text = hint
	text_input.tooltip_text = hint + " · Esc hides"
	var same_prompt := not _submitted_prompt.is_empty() and text_input.text == _submitted_prompt
	send_button.text = "Ask again" if same_prompt else "Send"
	send_button.disabled = _pending or text_input.text.strip_edges().is_empty() or over_limit
	retry_button.text = "Retry" if same_prompt else "Retry previous"
	retry_button.visible = _retryable
	retry_button.disabled = _pending
