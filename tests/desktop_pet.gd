extends Node

@onready var pet = $Bot

func _ready() -> void:
	var pw = pet.prompt_window
	var state_override := OS.get_environment("DORF_STATE_FILE")
	if state_override.is_empty():
		pw.state_path = OS.get_temp_dir().path_join("dorf_desktop_pet_test_%d.cfg" % OS.get_process_id())
		pw.load_state()
	else:
		assert(pw.state_path == state_override)
	assert(pw.get_prompt_history().is_empty())

	# Start a prompt while the first avatar poll is deliberately hanging.
	pet._poll_state()
	assert(pet.state_http.is_requesting)
	assert(pet.state_http.timeout > 0)
	pet._on_input_window_send("late")
	await _wait_for(func(): return pet._tts_loading, 3.0)
	assert(pet.state_http.is_requesting)
	assert(pet.prompt_window.response.text == "answer late")
	await _wait_for(func(): return pet.current_state == "drawing", 8.0)
	await _wait_for(func(): return pet._state_poll_interval > pet.STATE_POLL_S, 3.0)
	pet.set_process(false)
	await pet._sleep_s(4.0)
	assert(pet.current_state == "drawing" and pet.dorf.animation == &"thinking")
	pet.set_process(true)

	# Speech is published after the original 30s budget. Replay must only
	# fetch the WAV and preserve the accepted question's idempotency key.
	await _wait_for(func(): return not pet._tts_loading, 32.0)
	assert(pet._tts_player.stream == null)
	assert(not pet.prompt_window.replay_button.disabled)
	await pet._sleep_s(1.3)
	pet._replay_answer_audio()
	await _wait_for(func(): return pet._tts_player.playing, 3.0)
	pet._stop_answer_audio()
	assert(not pet._tts_player.playing)

	pet._on_input_window_send("slow")
	await _wait_for(func(): return pet._tts_loading, 3.0)
	pet._on_input_window_send("failed")
	await _wait_for(func(): return not pet._request_in_progress and not pet._tts_loading, 3.0)
	assert(pet.prompt_window.response.text == "answer failed")
	assert(pet.prompt_window.replay_button.disabled)
	assert(pet._tts_player.stream == null)
	pet._replay_answer_audio()
	assert(not pet._tts_loading)

	# Plain Enter sends through the real stub API (Enter to send is on by default).
	pw.text_input.text = "muted"
	pw._on_text_changed()
	_press_prompt_key(KEY_ENTER)
	await _wait_for(func(): return pet._tts_loading, 3.0)
	pet._set_audio_muted(true)
	await _wait_for(func(): return not pet._tts_loading, 3.0)
	assert(pet._tts_player.stream != null and not pet._tts_player.playing)
	assert(pet.prompt_window.replay_button.disabled)
	pet._set_audio_muted(false)
	assert(not pet.prompt_window.replay_button.disabled)

	# Prompt history recall with draft restoration and bounds.
	pw.text_input.text = ""
	pw._on_text_changed()
	assert(pw.get_prompt_history() == ["late", "slow", "failed", "muted"])
	pw.text_input.text = "working draft"
	pw._on_text_changed()
	assert(pw.recall_previous() and pw.text_input.text == "muted")
	assert(pw.text_input.get_caret_line() == 0)
	assert(pw.text_input.get_caret_column() == "muted".length())
	assert(pw.recall_previous() and pw.text_input.text == "failed")
	assert(pw.recall_previous() and pw.text_input.text == "slow")
	assert(pw.recall_previous() and pw.text_input.text == "late")
	assert(pw.recall_previous() and pw.text_input.text == "late")
	assert(pw.recall_next() and pw.text_input.text == "slow")
	assert(pw.recall_next() and pw.text_input.text == "failed")
	assert(pw.recall_next() and pw.text_input.text == "muted")
	assert(pw.recall_next() and pw.text_input.text == "working draft")
	assert(not pw.recall_next())

	# Up/Down only recall at the first/last logical line of multiline text.
	pw.text_input.text = "line one\nline two"
	pw._on_text_changed()
	pw.text_input.set_caret_line(1)
	pw.text_input.set_caret_column(3)
	_press_prompt_key(KEY_UP)
	assert(pw.text_input.text == "line one\nline two")
	assert(pw.text_input.get_caret_line() == 1)
	pw.text_input.set_caret_line(0)
	pw.text_input.set_caret_column(2)
	_press_prompt_key(KEY_UP)
	assert(pw.text_input.text == "muted")
	_press_prompt_key(KEY_DOWN)
	assert(pw.text_input.text == "line one\nline two")

	# Enter only sends when enabled and unmodified.
	var history_len: int = pw.get_prompt_history().size()
	pw.enter_check.button_pressed = false
	assert(not pw.enter_to_send)
	pw.text_input.text = "not sent"
	pw._on_text_changed()
	_press_prompt_key(KEY_ENTER)
	assert(pw.get_prompt_history().size() == history_len)
	pw.enter_check.button_pressed = true
	assert(pw.enter_to_send)
	pw.text_input.text = "also not sent"
	pw._on_text_changed()
	_press_prompt_key(KEY_ENTER, true)
	assert(pw.get_prompt_history().size() == history_len)

	# Live character counter and 4,000-character send guard.
	pw.text_input.text = "a".repeat(pw.MAX_PROMPT_CHARS)
	pw._on_text_changed()
	assert(pw.char_counter.text == "4000 / 4000")
	assert(not pw.send_button.disabled)
	assert(not pw.char_counter.has_theme_color_override("font_color"))
	pw.text_input.text = "a".repeat(pw.MAX_PROMPT_CHARS + 1)
	pw._on_text_changed()
	assert(pw.char_counter.text == "4001 / 4000")
	assert(pw.send_button.disabled)
	assert(pw.char_counter.has_theme_color_override("font_color"))
	_press_prompt_key(KEY_ENTER)
	assert(pw.get_prompt_history().size() == history_len)
	pw._on_button_pressed()
	assert(pw.get_prompt_history().size() == history_len)
	pw.text_input.text = ""
	pw._on_text_changed()
	assert(pw.char_counter.text == "0 / 4000")
	assert(pw.send_button.disabled)

	# A 422 API detail is surfaced instead of the generic HTTP error.
	var error_result := HTTPResult._from_array([
		HTTPRequest.RESULT_SUCCESS,
		422,
		PackedStringArray(["content-type: application/json"]),
		'{"detail":"Query exceeds 4000 characters"}'.to_utf8_buffer(),
	])
	pet._show_http_failure(error_result)
	assert(pw.status.text == "Query exceeds 4000 characters")
	assert(not pw.retry_button.visible)

	# Draft, history and the Enter option persist through the state file.
	pw.text_input.text = "persisted draft"
	pw._on_text_changed()
	pw.enter_check.button_pressed = false
	pw.flush_state()
	assert(FileAccess.file_exists(pw.state_path))
	pw.text_input.text = ""
	pw.enter_check.button_pressed = true
	pw.load_state()
	assert(pw.text_input.text == "persisted draft")
	assert(pw.get_prompt_history() == ["late", "slow", "failed", "muted"])
	assert(not pw.enter_to_send)
	pw.enter_check.button_pressed = true
	pw.text_input.text = ""
	pw._on_text_changed()

	# History stays bounded to the most recent 50 prompts.
	for i in range(60):
		pw.record_prompt("h%d" % i)
	var bounded: Array[String] = pw.get_prompt_history()
	assert(bounded.size() == 50)
	assert(bounded[0] == "h10" and bounded[49] == "h59")

	# Showing the input window focuses the prompt; Escape hides it.
	pw.text_input.text = ""
	pw._on_text_changed()
	pet.toggle_window()
	await get_tree().process_frame
	assert(pw.visible)
	assert(pw.position.x >= 0)
	assert(pw.text_input.has_focus())
	_press_prompt_key(KEY_ESCAPE)
	assert(not pw.visible)

	print("Desktop pet checks passed")
	get_tree().quit()

func _press_prompt_key(keycode: int, shift := false) -> void:
	var event := InputEventKey.new()
	event.keycode = keycode
	event.physical_keycode = keycode
	event.shift_pressed = shift
	event.pressed = true
	pet.prompt_window._on_text_input_gui_input(event)

func _wait_for(condition: Callable, budget: float) -> void:
	var deadline := Time.get_ticks_msec() + int(budget * 1000)
	while not condition.call():
		if Time.get_ticks_msec() >= deadline:
			push_error("Desktop pet condition timed out")
			get_tree().quit(1)
			return
		await get_tree().process_frame
