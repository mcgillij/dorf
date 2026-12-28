extends Window

const MarkdownView := preload("res://prefab/markdown_view.gd")

signal audio_mute_toggled(muted: bool)
signal audio_stop_requested
signal audio_replay_requested
signal audio_volume_changed(volume: float)
signal request_pause_requested
signal request_cancel_requested
signal connection_retry_requested
signal follow_up_requested
signal reference_removed
signal quick_check_requested(id: String, label: String)
signal history_requested
signal settings_requested
signal link_open_requested(url: String)

const MAX_PROMPT_CHARS := 4000
const PROMPT_HISTORY_LIMIT := 50
const DEFAULT_STATE_PATH := "user://dorf_state.cfg"
const STATE_PATH_ENV := "DORF_STATE_FILE"
const DRAFT_SAVE_DELAY_S := 0.5
const WARNING_COLOR := Color(1.0, 0.42, 0.38, 1.0)
const HINT_ENTER_SEND := "Enter sends · Shift+Enter newline · Up/Down history"
const HINT_SHORTCUT_SEND := "Ctrl+Enter sends · Up/Down history"

@onready var text_input: TextEdit = %text_input
@onready var response: MarkdownView = %response
@onready var status: Label = %RequestStatus
@onready var send_button: Button = %SendButton
@onready var retry_button: Button = %RetryButton
@onready var mute_button: Button = %MuteButton
@onready var stop_button: Button = %StopButton
@onready var replay_button: Button = %ReplayButton
@onready var char_counter: Label = %CharCounter
@onready var key_hint: Label = %KeyHint
@onready var enter_check: CheckBox = %EnterToSendCheck

var pause_button: Button
var cancel_button: Button
var connection_label: Label
var reconnect_button: Button
var reference_row: HBoxContainer
var reference_label: Label
var remove_reference_button: Button
var quick_row: HBoxContainer
var quick_buttons: HBoxContainer
var quick_label: Label
var history_button: Button
var settings_button: Button
var follow_up_button: Button
var copy_answer_button: Button
var volume_slider: HSlider
var links_box: VBoxContainer

var _pending := false
var _retryable := false
var _paused := false
var _in_progress := false
var _has_request_id := false
var _can_cancel := false
var _cancel_busy := false
var _has_response := false
var _follow_up_supported := false
var _submitted_prompt := ""
var _prompt_history: Array[String] = []
var _history_index := -1
var _history_stash := ""
var _draft_timer: Timer
var _state_dirty := false
var state_path := ""
var enter_to_send := true
var max_prompt_chars := MAX_PROMPT_CHARS
var audio_volume := 1.0
var audio_muted := false
var _quick_defs: Array = [
	{"id": "service health", "label": "Service health"},
	{"id": "gpu load", "label": "GPU load"},
]

func _ready() -> void:
	state_path = _resolve_state_path()
	_draft_timer = Timer.new()
	_draft_timer.one_shot = true
	_draft_timer.wait_time = DRAFT_SAVE_DELAY_S
	_draft_timer.timeout.connect(save_state)
	add_child(_draft_timer)
	_build_extra_ui()
	if response != null:
		response.link_clicked.connect(_on_response_link_clicked)
	text_input.text_changed.connect(_on_text_changed)
	text_input.gui_input.connect(_on_text_input_gui_input)
	enter_check.toggled.connect(_on_enter_to_send_toggled)
	close_requested.connect(_on_close_requested)
	visibility_changed.connect(_on_visibility_changed)
	load_state()

func _insert_before(node: Node, anchor: Node) -> void:
	var parent := anchor.get_parent()
	parent.add_child(node)
	parent.move_child(node, anchor.get_index())

func _build_extra_ui() -> void:
	var vbox: VBoxContainer = $Panel/MarginContainer/VBoxContainer
	var actions: HBoxContainer = vbox.get_node("Actions")
	var header: HBoxContainer = vbox.get_node("AnswerHeader")

	connection_label = Label.new()
	connection_label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	connection_label.add_theme_font_size_override("font_size", 12)
	connection_label.text = "Checking connection…"
	reconnect_button = Button.new()
	reconnect_button.text = "Retry connection"
	reconnect_button.visible = false
	reconnect_button.pressed.connect(func() -> void: connection_retry_requested.emit())
	var connection_row := HBoxContainer.new()
	connection_row.add_theme_constant_override("separation", 8)
	connection_row.add_child(connection_label)
	connection_row.add_child(reconnect_button)
	_insert_before(connection_row, text_input)

	reference_row = HBoxContainer.new()
	reference_row.add_theme_constant_override("separation", 8)
	reference_row.visible = false
	reference_label = Label.new()
	reference_label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	reference_label.add_theme_font_size_override("font_size", 12)
	reference_label.clip_text = true
	remove_reference_button = Button.new()
	remove_reference_button.text = "Remove"
	remove_reference_button.pressed.connect(func() -> void: reference_removed.emit())
	reference_row.add_child(reference_label)
	reference_row.add_child(remove_reference_button)
	_insert_before(reference_row, text_input)

	quick_row = HBoxContainer.new()
	quick_row.add_theme_constant_override("separation", 6)
	quick_label = Label.new()
	quick_label.add_theme_font_size_override("font_size", 12)
	quick_label.text = "Quick checks"
	quick_row.add_child(quick_label)
	quick_buttons = HBoxContainer.new()
	quick_buttons.add_theme_constant_override("separation", 4)
	quick_row.add_child(quick_buttons)
	history_button = Button.new()
	history_button.text = "History"
	history_button.pressed.connect(func() -> void: history_requested.emit())
	quick_row.add_child(history_button)
	settings_button = Button.new()
	settings_button.text = "Settings"
	settings_button.pressed.connect(func() -> void: settings_requested.emit())
	quick_row.add_child(settings_button)
	_insert_before(quick_row, actions)

	pause_button = Button.new()
	pause_button.text = "Pause waiting"
	pause_button.tooltip_text = "Stop waiting on this screen and keep the request recoverable."
	pause_button.pressed.connect(func() -> void: request_pause_requested.emit())
	actions.add_child(pause_button)
	cancel_button = Button.new()
	cancel_button.text = "Cancel request"
	cancel_button.tooltip_text = "Ask the server to cancel this request."
	cancel_button.pressed.connect(func() -> void: request_cancel_requested.emit())
	actions.add_child(cancel_button)

	follow_up_button = Button.new()
	follow_up_button.text = "Ask about this"
	follow_up_button.tooltip_text = "Ask a follow-up using this answer as context."
	follow_up_button.visible = false
	follow_up_button.pressed.connect(func() -> void: follow_up_requested.emit())
	header.add_child(follow_up_button)
	copy_answer_button = Button.new()
	copy_answer_button.text = "Copy"
	copy_answer_button.tooltip_text = "Copy the answer to the clipboard."
	copy_answer_button.pressed.connect(_on_copy_answer_pressed)
	header.add_child(copy_answer_button)
	volume_slider = HSlider.new()
	volume_slider.min_value = 0.0
	volume_slider.max_value = 1.0
	volume_slider.step = 0.05
	volume_slider.value = audio_volume
	volume_slider.custom_minimum_size = Vector2(80, 0)
	volume_slider.tooltip_text = "Speech volume"
	volume_slider.value_changed.connect(_on_volume_changed)
	header.add_child(volume_slider)

	links_box = VBoxContainer.new()
	links_box.visible = false
	links_box.add_theme_constant_override("separation", 4)
	vbox.add_child(links_box)
	vbox.move_child(links_box, response.get_index() + 1)
	_rebuild_quick_buttons()

func _rebuild_quick_buttons() -> void:
	if quick_buttons == null:
		return
	for child in quick_buttons.get_children():
		child.free()
	for item in _quick_defs:
		if not item is Dictionary:
			continue
		var id := str(item.get("id", ""))
		var label := str(item.get("label", id))
		if id.is_empty() or label.is_empty():
			continue
		var button := Button.new()
		button.text = label
		button.tooltip_text = "Send a quick check: " + label
		button.pressed.connect(_on_quick_button_pressed.bind(id, label))
		quick_buttons.add_child(button)

func _on_quick_button_pressed(id: String, label: String) -> void:
	quick_check_requested.emit(id, label)

func set_quick_checks(defs: Array) -> void:
	if defs.is_empty():
		return
	_quick_defs = defs.duplicate(true)
	_rebuild_quick_buttons()

func set_max_prompt_chars(limit: int) -> void:
	max_prompt_chars = maxi(limit, 1)
	_update_controls()

func set_follow_up_supported(enabled: bool) -> void:
	_follow_up_supported = enabled
	if follow_up_button != null:
		follow_up_button.visible = enabled and _has_response and response.text.strip_edges() != ""

func set_reference(text: String) -> void:
	if reference_row == null:
		return
	reference_row.visible = true
	reference_label.text = "About: " + text
	reference_label.tooltip_text = text

func clear_reference() -> void:
	if reference_row != null:
		reference_row.visible = false
		reference_label.text = ""
		reference_label.tooltip_text = ""

func has_reference() -> bool:
	return reference_row != null and reference_row.visible

func set_links(links: Array) -> void:
	if links_box == null:
		return
	for child in links_box.get_children():
		child.free()
	links_box.visible = not links.is_empty()
	for url in links:
		if not url is String or not (url as String).begins_with("http"):
			continue
		var button := Button.new()
		var shown := url as String
		if shown.length() > 72:
			shown = shown.substr(0, 69) + "…"
		button.text = shown
		button.tooltip_text = url
		button.size_flags_horizontal = Control.SIZE_SHRINK_BEGIN
		button.pressed.connect(_on_link_button_pressed.bind(url))
		links_box.add_child(button)

func _on_link_button_pressed(url: String) -> void:
	link_open_requested.emit(url)

func _on_response_link_clicked(url: String) -> void:
	link_open_requested.emit(url)

func show_connection_status(text: String, offline: bool) -> void:
	if connection_label != null:
		connection_label.text = text
		connection_label.tooltip_text = text
		connection_label.add_theme_color_override("font_color", WARNING_COLOR if offline else Color(0.7, 0.85, 0.72, 1.0))
	if reconnect_button != null:
		reconnect_button.visible = offline

func set_request_controls(in_progress: bool, has_id: bool, paused: bool, can_cancel: bool, cancel_busy: bool = false) -> void:
	_in_progress = in_progress
	_has_request_id = has_id
	_paused = paused
	_can_cancel = can_cancel
	_cancel_busy = cancel_busy
	_update_controls()

func show_stage_text(message: String) -> void:
	if status != null and not message.is_empty():
		status.text = message

func _on_copy_answer_pressed() -> void:
	if response.text.is_empty():
		return
	DisplayServer.clipboard_set(response.text)
	status.text = "Answer copied."

func _on_volume_changed(value: float) -> void:
	audio_volume = clampf(value, 0.0, 1.0)
	audio_volume_changed.emit(audio_volume)
	_mark_state_dirty()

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
	audio_muted = false
	audio_volume = 1.0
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
		var saved_muted: Variant = cfg.get_value("audio", "muted", false)
		if saved_muted is bool:
			audio_muted = saved_muted
		var saved_volume: Variant = cfg.get_value("audio", "volume", 1.0)
		if saved_volume is float or saved_volume is int:
			audio_volume = clampf(float(saved_volume), 0.0, 1.0)
	enter_check.set_pressed_no_signal(enter_to_send)
	if volume_slider != null:
		volume_slider.set_value_no_signal(audio_volume)
		mute_button.set_pressed_no_signal(audio_muted)
		mute_button.text = "Unmute" if audio_muted else "Mute"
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
	cfg.set_value("audio", "muted", audio_muted)
	cfg.set_value("audio", "volume", audio_volume)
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
	return text_input.text.length() > max_prompt_chars

func _on_retry_pressed() -> void:
	if retry_button.visible and not retry_button.disabled:
		EventBus.input_window_retry.emit()

func _on_mute_toggled(muted: bool) -> void:
	audio_muted = muted
	audio_mute_toggled.emit(muted)
	_mark_state_dirty()

func _on_stop_pressed() -> void:
	audio_stop_requested.emit()

func _on_replay_pressed() -> void:
	audio_replay_requested.emit()

func _on_enter_to_send_toggled(enabled: bool) -> void:
	enter_to_send = enabled
	_update_controls()
	_mark_state_dirty()

func show_audio_controls(muted: bool, can_stop: bool, can_replay: bool) -> void:
	if audio_muted != muted:
		audio_muted = muted
		_mark_state_dirty()
	mute_button.set_pressed_no_signal(muted)
	mute_button.text = "Unmute" if muted else "Mute"
	stop_button.disabled = not can_stop
	replay_button.disabled = not can_replay

func show_pending(message: String, prompt: String) -> void:
	_submitted_prompt = prompt
	_pending = true
	_retryable = false
	_paused = false
	_in_progress = true
	status.text = message
	_update_controls()

func show_paused(message: String, has_id: bool) -> void:
	_pending = false
	_retryable = false
	_paused = true
	_in_progress = false
	_has_request_id = has_id
	status.text = message
	_update_controls()

func show_notice(message: String) -> void:
	_pending = false
	_retryable = false
	_paused = false
	_in_progress = false
	_has_request_id = false
	status.text = message
	_update_controls()

func show_error(message: String, retryable: bool) -> void:
	_pending = false
	_retryable = retryable
	_paused = false
	_in_progress = false
	status.text = message
	_update_controls()

func show_response(text: String, links: Array = []) -> void:
	_pending = false
	_retryable = false
	_paused = false
	_in_progress = false
	_has_request_id = false
	_has_response = not text.strip_edges().is_empty()
	status.text = ""
	response.text = text
	set_links(links)
	if follow_up_button != null:
		follow_up_button.visible = _follow_up_supported and _has_response
	_update_controls()

func _update_controls() -> void:
	var limit := max_prompt_chars
	var length := text_input.text.length()
	var over_limit := length > limit
	char_counter.text = "%d / %d" % [length, limit]
	if over_limit:
		char_counter.add_theme_color_override("font_color", WARNING_COLOR)
		char_counter.tooltip_text = "Prompt is %d characters over the %d character limit." % [length - limit, limit]
	else:
		char_counter.remove_theme_color_override("font_color")
		char_counter.tooltip_text = "Prompt character count (limit %d)." % limit
	var hint := HINT_ENTER_SEND if enter_to_send else HINT_SHORTCUT_SEND
	key_hint.text = hint
	text_input.tooltip_text = hint + " · Esc hides"
	var same_prompt := not _submitted_prompt.is_empty() and text_input.text == _submitted_prompt
	send_button.text = "Ask again" if same_prompt else "Send"
	send_button.disabled = _pending or text_input.text.strip_edges().is_empty() or over_limit
	if _paused:
		retry_button.text = "Check for reply" if _has_request_id else "Retry"
	elif same_prompt:
		retry_button.text = "Retry"
	else:
		retry_button.text = "Retry previous"
	retry_button.visible = _retryable or _paused
	retry_button.disabled = _pending
	if pause_button != null:
		pause_button.visible = _in_progress and not _paused
		pause_button.disabled = not _in_progress or _paused
	if cancel_button != null:
		cancel_button.visible = _can_cancel and _has_request_id and (_in_progress or _paused)
		cancel_button.disabled = not cancel_button.visible or _cancel_busy
		cancel_button.text = "Cancelling…" if _cancel_busy else "Cancel request"
	if copy_answer_button != null:
		copy_answer_button.disabled = response.text.is_empty()
	if follow_up_button != null:
		follow_up_button.visible = _follow_up_supported and _has_response and response.text.strip_edges() != ""
