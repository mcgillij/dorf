extends Window

signal audio_mute_toggled(muted: bool)
signal audio_stop_requested
signal audio_replay_requested

@onready var text_input: TextEdit = %text_input
@onready var response: TextEdit = %response
@onready var status: Label = %RequestStatus
@onready var send_button: Button = %SendButton
@onready var retry_button: Button = %RetryButton
@onready var mute_button: Button = %MuteButton
@onready var stop_button: Button = %StopButton
@onready var replay_button: Button = %ReplayButton

var _pending := false
var _retryable := false
var _submitted_prompt := ""

func _ready() -> void:
	text_input.text_changed.connect(_update_controls)
	close_requested.connect(hide)
	_update_controls()

func _on_button_pressed() -> void:
	if not send_button.disabled:
		EventBus.input_window_send.emit(text_input.text)

func _on_retry_pressed() -> void:
	if retry_button.visible and not retry_button.disabled:
		EventBus.input_window_retry.emit()

func _on_mute_toggled(muted: bool) -> void:
	audio_mute_toggled.emit(muted)

func _on_stop_pressed() -> void:
	audio_stop_requested.emit()

func _on_replay_pressed() -> void:
	audio_replay_requested.emit()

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
	var same_prompt := not _submitted_prompt.is_empty() and text_input.text == _submitted_prompt
	send_button.text = "Ask again" if same_prompt else "Send"
	send_button.disabled = _pending or text_input.text.strip_edges().is_empty()
	retry_button.text = "Retry" if same_prompt else "Retry previous"
	retry_button.visible = _retryable
	retry_button.disabled = _pending
