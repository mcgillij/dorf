extends Node

@onready var pet = $Bot

func _ready() -> void:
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

	pet._on_input_window_send("muted")
	await _wait_for(func(): return pet._tts_loading, 3.0)
	pet._set_audio_muted(true)
	await _wait_for(func(): return not pet._tts_loading, 3.0)
	assert(pet._tts_player.stream != null and not pet._tts_player.playing)
	assert(pet.prompt_window.replay_button.disabled)
	pet._set_audio_muted(false)
	assert(not pet.prompt_window.replay_button.disabled)
	print("Desktop pet checks passed")
	get_tree().quit()

func _wait_for(condition: Callable, budget: float) -> void:
	var deadline := Time.get_ticks_msec() + int(budget * 1000)
	while not condition.call():
		if Time.get_ticks_msec() >= deadline:
			push_error("Desktop pet condition timed out")
			get_tree().quit(1)
			return
		await get_tree().process_frame
