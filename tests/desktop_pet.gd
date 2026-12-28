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

	# ---- Batch 3 client parity ----
	await _wait_for(func(): return pet._caps_loaded, 4.0)
	assert(bool(pet._capabilities.get("request_cancel", false)))
	assert(bool(pet._capabilities.get("unified_stages", false)))
	assert(bool(pet._capabilities.get("desktop_followup", false)))
	assert(bool(pet._capabilities.get("desktop_quick_checks", false)))
	pet._on_history_clear()
	assert(not pw.cancel_button.visible)

	# Unified stages show stage, queue position and elapsed time in the status line.
	pet._on_input_window_send("stage-me")
	await _wait_for(func(): return "Queued" in pw.status.text and "position" in pw.status.text, 5.0)
	await _wait_for(func(): return pw.response.text == "answer stage-me", 5.0)
	assert(not pet._request_in_progress)

	# Result links, follow-up reference strip, and per-server history.
	pet._on_input_window_send("linked")
	await _wait_for(func(): return pw.response.text.begins_with("See [docs]"), 5.0)
	assert(pw.links_box.visible and pw.links_box.get_child_count() == 3)
	var link_urls: Array = []
	for button in pw.links_box.get_children():
		link_urls.append(button.tooltip_text)
	assert("https://example.com/source" in link_urls)
	assert("https://example.com/docs" in link_urls)
	assert("https://example.com/extra" in link_urls)
	assert(pw.follow_up_button.visible)
	assert(pet._history.size() >= 2)
	assert(pet._history[0]["prompt"] == "linked" and pet._history[0]["id"] == "linked")
	assert("https://example.com/source" in pet._history[0]["links"])
	pet._on_follow_up_requested()
	assert(pw.reference_row.visible)
	pw.text_input.text = "more detail"
	pw._on_text_changed()
	pet._on_input_window_send("more detail")
	await _wait_for(func(): return pw.response.text == "answer more detail", 5.0)
	assert(pet._followup_question == "linked")
	assert(pet._followup_answer.contains("https://example.com/extra"))
	pet._on_reference_removed()
	assert(not pw.reference_row.visible)
	assert(pw.follow_up_button.visible)

	# History window lists, copies and exports the per-server transcript.
	pet._on_history_requested()
	await get_tree().process_frame
	assert(pet._history_window.visible)
	assert(pet._history_window.list.item_count == pet._history.size())
	pet._history_window.list.select(0)
	pet._history_window._on_item_selected(0)
	assert(not pet._history_window.copy_button.disabled)
	pet._history_window.copy_button.emit_signal("pressed")
	assert(pet._history_window.summary_label.text == "Copied reply.")
	pet._history_window.export_button.emit_signal("pressed")
	assert(FileAccess.file_exists(pet.last_export_path))
	pet._history_window.hide()
	assert(FileAccess.file_exists(pet.history_path))

	# Advertised quick-check buttons send the canonical quick-check payload.
	pw.quick_buttons.get_child(1).emit_signal("pressed")
	await _wait_for(func(): return pw.response.text == "answer GPU load", 5.0)
	assert(pet._history[0]["prompt"] == "GPU load")

	# Legacy server without capability discovery uses conservative local fallbacks.
	var current_base: String = pet.fastapi_endpoint
	var legacy_url := OS.get_environment("DORF_LEGACY_URL")
	pet._on_settings_saved(legacy_url, "", false)
	await _wait_for(func(): return pet.fastapi_endpoint == legacy_url and pet._caps_loaded, 5.0)
	assert(not bool(pet._capabilities.get("request_cancel", true)))
	assert(not bool(pet._capabilities.get("unified_stages", true)))
	assert(not bool(pet._capabilities.get("desktop_followup", true)))
	assert(not bool(pet._capabilities.get("desktop_quick_checks", true)))
	assert(not pw.cancel_button.visible)
	assert(pet._history.is_empty())
	# Quick check falls back to a normal question without a quick_check field.
	pw.quick_buttons.get_child(0).emit_signal("pressed")
	await _wait_for(func(): return pw.response.text == "answer Service health", 5.0)
	assert(pet._history[0]["prompt"] == "Service health")
	assert(not pw.follow_up_button.visible)
	# Legacy long-poll wait can be paused, persisted, recovered after "restart", and resumed.
	pet._on_input_window_send("legacy-slow")
	await _wait_for(func(): return pet._response_id == "legacy-slow" and pet._request_in_progress, 3.0)
	assert(pw.pause_button.visible)
	assert(not pw.cancel_button.visible)
	pet._on_request_pause_requested()
	assert(pet._paused and "paused" in pw.status.text.to_lower())
	assert(pw.retry_button.visible and pw.retry_button.text == "Check for reply")
	assert(FileAccess.file_exists(pet.request_path))
	pet._request_key = ""
	pet._response_id = ""
	pet._submitted_prompt = ""
	pet._load_request_record()
	assert(pet._paused and pet._response_id == "legacy-slow")
	assert(pw.retry_button.text == "Check for reply")
	pet._on_input_window_retry()
	await _wait_for(func(): return pw.response.text == "answer legacy-slow", 5.0)
	assert(not pet._paused)
	# Text URLs are still clickable/displayed with local link extraction.
	pet._on_input_window_send("legacy-link")
	await _wait_for(func(): return pw.response.text.begins_with("Visit https://example.com/legacy"), 5.0)
	assert(pw.links_box.visible and pw.links_box.get_child_count() >= 1)
	# Clearing legacy history does not touch the base server transcript.
	pet._on_history_clear()
	assert(pet._history.is_empty())
	pet._on_settings_saved(current_base, "", false)
	await _wait_for(func(): return pet.fastapi_endpoint == current_base and pet._caps_loaded and bool(pet._capabilities.get("request_cancel", false)), 5.0)
	assert(pet._history.size() >= 3)

	# Server cancel accepted, 404 and 409 semantics.
	var history_before_cancel: int = pet._history.size()
	pet._on_input_window_send("cancel-me")
	await _wait_for(func(): return pet._response_id == "cancel-me" and pet._request_in_progress and pw.cancel_button.visible, 5.0)
	pet._on_request_cancel_requested()
	await _wait_for(func(): return pw.status.text.contains("cancelled"), 5.0)
	assert(not pet._request_in_progress and pet._response_id == "")
	assert(pet._history.size() == history_before_cancel)

	pet._on_input_window_send("cancel-404")
	await _wait_for(func(): return pet._response_id == "cancel-404" and pet._request_in_progress and pw.cancel_button.visible, 5.0)
	pet._on_request_cancel_requested()
	await _wait_for(func(): return pw.status.text.contains("expired") or pw.status.text.contains("unknown"), 5.0)
	assert(not pet._request_in_progress and pet._response_id == "")

	pet._on_input_window_send("cancel-409")
	await _wait_for(func(): return pet._response_id == "cancel-409" and pet._request_in_progress and pw.cancel_button.visible, 5.0)
	pet._on_request_cancel_requested()
	await _wait_for(func(): return pet._paused and pw.retry_button.text == "Check for reply", 5.0)
	assert(pw.retry_button.visible)
	pet._on_input_window_retry()
	await _wait_for(func(): return pw.response.text == "answer cancel-409", 5.0)

	# Muted submit uses on-demand speech and requests audio lazily on Replay.
	pw.volume_slider.value = 0.5
	assert(is_equal_approx(pw.audio_volume, 0.5))
	assert(is_equal_approx(pet._audio_volume, 0.5))
	pet._set_audio_muted(true)
	pw.flush_state()
	pw.load_state()
	assert(pw.audio_muted and is_equal_approx(pw.audio_volume, 0.5))
	pet._on_input_window_send("quiet-new")
	await _wait_for(func(): return pw.response.text == "quiet answer", 5.0)
	await pet._sleep_s(0.4)
	assert(pet._speech_needs_request and not pet._tts_loading)
	assert(pet._answer_audio_id == "quiet-new")
	assert(pw.replay_button.disabled)
	pet._set_audio_muted(false)
	assert(not pw.replay_button.disabled)
	pet._replay_answer_audio()
	await _wait_for(func(): return pet._tts_player.playing, 4.0)
	pet._stop_answer_audio()
	pw.volume_slider.value = 1.0

	# New reply while hidden shows a badge; opening the window clears it.
	if pw.visible:
		pet.toggle_window()
	assert(not pw.visible)
	pet._on_input_window_send("hidden-reply")
	await _wait_for(func(): return pw.response.text == "answer hidden-reply", 5.0)
	assert(pet._unseen_reply and pet._new_reply_badge.visible)
	pet.toggle_window()
	assert(pw.visible and not pet._unseen_reply and not pet._new_reply_badge.visible)
	pet.toggle_window()
	assert(not pw.visible)

	# Settings dialog: health diagnostics, offline save and persisted per-server token.
	pet._on_settings_requested()
	await get_tree().process_frame
	assert(pet._settings_window.visible)
	pet._settings_window.url_edit.text = current_base
	pet._settings_window.token_edit.text = "test-token"
	pet._settings_window.test_button.emit_signal("pressed")
	await _wait_for(func(): return "Connected" in pet._settings_window.feedback_label.text and "test-1" in pet._settings_window.feedback_label.text, 5.0)
	pet._settings_window.auto_open_check.button_pressed = true
	pet._settings_window.save_button.emit_signal("pressed")
	await pet._sleep_s(0.2)
	assert(FileAccess.file_exists(pet.settings_path))
	assert(pet.api_token == "test-token" and pet._auto_open)
	pet._load_connection_settings(false)
	assert(pet.fastapi_endpoint == current_base and pet.api_token == "test-token")
	pet._on_settings_saved("http://127.0.0.1:1", "", false)
	await _wait_for(func(): return pw.reconnect_button.visible, 8.0)
	assert(pet.fastapi_endpoint == "http://127.0.0.1:1")
	pet._on_settings_saved(current_base, "test-token", false)
	await _wait_for(func(): return pet.fastapi_endpoint == current_base and pet._caps_loaded and bool(pet._capabilities.get("request_cancel", false)), 5.0)

	# Connection health retry honors Retry-After with bounded backoff and manual retry.
	pet.set_process(false)
	var retry_url := OS.get_environment("DORF_RETRY_URL")
	pet._on_settings_saved(retry_url, "", false)
	await _wait_for(func(): return pet.fastapi_endpoint == retry_url and pet._state_poll_interval >= 2.0 and pw.reconnect_button.visible, 6.0)
	assert(pet._state_poll_interval <= pet.STATE_BACKOFF_HARD_MAX_S)
	pet._on_connection_retry_requested()
	await _wait_for(func(): return pw.connection_label.text == "Connected", 5.0)
	pet.set_process(true)

	# Advertised limits update the prompt guard instead of hardcoded 4,000.
	var small_url := OS.get_environment("DORF_SMALL_URL")
	pet._on_settings_saved(small_url, "", false)
	await _wait_for(func(): return pet.fastapi_endpoint == small_url and pet._caps_loaded and int(pet._capabilities.get("max_prompt_chars", 0)) == 250, 5.0)
	assert(pw.max_prompt_chars == 250)
	pw.text_input.text = "x".repeat(260)
	pw._on_text_changed()
	assert(pw.send_button.disabled)
	assert(pw.char_counter.text == "260 / 250")
	pw.text_input.text = ""
	pw._on_text_changed()

	# Context menu and window state persistence hooks.
	assert(pet._pet_menu.item_count >= 6)
	pet._on_pet_menu_id_pressed(pet.MENU_ALWAYS_ON_TOP)
	pet._on_pet_menu_id_pressed(pet.MENU_ALWAYS_ON_TOP)
	pet._save_window_state()
	assert(FileAccess.file_exists(pet.window_path))

	# ---- X15 additional feature coverage ----
	pet._on_settings_saved(current_base, "test-token", false)
	await _wait_for(func(): return pet.fastapi_endpoint == current_base and pet._caps_loaded and bool(pet._capabilities.get("request_cancel", false)), 5.0)

	# Settings details list advertised capabilities; empty URLs are rejected.
	pet._on_settings_requested()
	await get_tree().process_frame
	assert(pet._settings_window.visible)
	assert(pet._settings_window.details_label.text.contains("Capabilities:"))
	assert(pet._settings_window.details_label.text.contains("on-demand speech"))
	assert(pet._settings_window.details_label.text.contains("follow-up"))
	pet._settings_window.close_button.emit_signal("pressed")
	assert(not pet._settings_window.visible)
	pet._settings_window.show_settings(current_base, "test-token", pet._settings_details_text(), false, "Dorf Desktop")
	pet._settings_window.url_edit.text = "   "
	pet._settings_window.test_button.emit_signal("pressed")
	assert(pet._settings_window.feedback_label.text.contains("Enter a full server URL"))
	pet._settings_window.close_button.emit_signal("pressed")

	# A failing health probe surfaces the server detail instead of a bare status.
	var bad_health_url := current_base + "/badhealth"
	pet._settings_window.show_settings(bad_health_url, "", pet._settings_details_text(), false, "Dorf Desktop")
	pet._settings_window.test_button.emit_signal("pressed")
	await _wait_for(func(): return pet._settings_window.feedback_label.text.contains("HTTP 503"), 5.0)
	assert(pet._settings_window.feedback_label.text.contains("Redis unreachable"))
	pet._settings_window.close_button.emit_signal("pressed")

	# Servers without /api/capabilities fall back to /api/version metadata.
	var version_url := current_base + "/versiononly"
	pet._on_settings_saved(version_url, "", false)
	await _wait_for(func(): return pet.fastapi_endpoint == version_url and pet._caps_loaded and bool(pet._capabilities.get("request_cancel", false)), 5.0)
	assert(bool(pet._capabilities.get("desktop_quick_checks", false)))
	pet._on_settings_saved(current_base, "test-token", false)
	await _wait_for(func(): return pet.fastapi_endpoint == current_base and pet._caps_loaded and bool(pet._capabilities.get("request_cancel", false)), 5.0)

	# A real 422 submit response shows the API detail and is not retryable.
	var history_before_422: int = pet._history.size()
	pet._on_input_window_send("reject-422")
	await _wait_for(func(): return pw.status.text == "Query exceeds 4000 characters", 5.0)
	assert(not pet._request_in_progress)
	assert(not pw.retry_button.visible)
	assert(pet._history.size() == history_before_422)

	# Retry after the bounded recovery window expires clears the request.
	pet._on_input_window_send("retry-503")
	await _wait_for(func(): return pw.status.text.contains("Try Retry in a moment"), 5.0)
	assert(pet._request_key != "" and pw.retry_button.visible)
	pet._retry_deadline_ms = 0
	pet._on_input_window_retry()
	await _wait_for(func(): return pw.status.text == "The retry window expired. Choose Ask again.", 3.0)
	assert(pet._request_key == "")
	assert(not pw.retry_button.visible)
	var expired_cfg := ConfigFile.new()
	if expired_cfg.load(pet.request_path) == OK:
		var expired_records: Variant = expired_cfg.get_value("requests", "records", {})
		assert(not (expired_records as Dictionary).has(current_base))

	# Saved history entries can refresh from the server or report expiry.
	pet._remember_history("recover question", "stale text", "recover-ok", [])
	pet._on_history_recover(0)
	await _wait_for(func(): return pet._history[0]["text"].contains("Recovered https://example.com/recovered"), 5.0)
	assert(pet._history_window.summary_label.text == "Recovered reply from the server.")
	assert(pet._history[0]["links"].has("https://example.com/recovered"))
	pet._remember_history("gone question", "stale text", "recover-gone", [])
	pet._on_history_recover(0)
	await _wait_for(func(): return pet._history_window.summary_label.text.contains("no longer available"), 5.0)

	# On-demand speech cooldown keeps Replay available for a later retry.
	pet._set_audio_muted(true)
	pet._on_input_window_send("speech-429")
	await _wait_for(func(): return pw.response.text == "quiet cooldown", 5.0)
	await pet._sleep_s(0.3)
	assert(pet._speech_needs_request and pet._answer_audio_id == "speech-429")
	assert(pw.replay_button.disabled)
	pet._set_audio_muted(false)
	assert(not pw.replay_button.disabled)
	pet._replay_answer_audio()
	await _wait_for(func(): return pw.status.text.contains("cooling down") and pw.status.text.contains("15 seconds"), 5.0)
	assert(pet._speech_needs_request and not pet._tts_loading)
	assert(not pw.replay_button.disabled)
	pet._replay_answer_audio()
	await _wait_for(func(): return pet._tts_player.playing, 5.0)
	assert(not pet._speech_needs_request)
	# Muting while audio is playing stops playback but keeps the loaded stream.
	pet._set_audio_muted(true)
	assert(not pet._tts_player.playing)
	assert(pet._tts_player.stream != null)
	pet._set_audio_muted(false)
	pet._stop_answer_audio()

	# New context-menu entries and window-state restore paths.
	pet._on_pet_menu_id_pressed(pet.MENU_MUTE)
	assert(pet._audio_muted)
	pet._on_pet_menu_id_pressed(pet.MENU_MUTE)
	assert(not pet._audio_muted)
	pet._on_pet_menu_id_pressed(pet.MENU_SETTINGS)
	await get_tree().process_frame
	assert(pet._settings_window.visible)
	pet._settings_window.close_button.emit_signal("pressed")
	pet._on_pet_menu_id_pressed(pet.MENU_HISTORY)
	await get_tree().process_frame
	assert(pet._history_window.visible)
	pet._history_window.hide()
	pet._on_pet_menu_id_pressed(pet.MENU_RESET_POSITION)
	assert(FileAccess.file_exists(pet.window_path))
	var saved_on_top: bool = get_window().always_on_top
	pet._save_window_state()
	get_window().always_on_top = not saved_on_top
	pet._load_window_state()
	assert(get_window().always_on_top == saved_on_top)

	# Invalid saved memory sessions are replaced and persisted.
	var previous_session: String = pet._memory_session_id
	var memory_cfg := ConfigFile.new()
	memory_cfg.set_value("memory", "session_id", "bad session!")
	memory_cfg.save(pet.memory_path)
	pet._load_memory_session()
	assert(pet._memory_session_id != "bad session!" and pet._valid_memory_session(pet._memory_session_id))
	assert(pet._memory_session_id != previous_session)
	var reloaded_memory := ConfigFile.new()
	assert(reloaded_memory.load(pet.memory_path) == OK)
	assert(reloaded_memory.get_value("memory", "session_id", "") == pet._memory_session_id)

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
