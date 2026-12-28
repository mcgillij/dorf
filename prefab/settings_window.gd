extends Window

signal saved(url: String, token: String, auto_open: bool, notifications: bool)
signal test_requested(url: String, token: String)
signal about_requested

var url_edit: LineEdit
var token_edit: LineEdit
var feedback_label: Label
var details_label: Label
var version_label: Label
var auto_open_check: CheckBox
var notifications_check: CheckBox
var about_button: Button
var test_button: Button
var save_button: Button
var close_button: Button

func _init() -> void:
	title = "Connection settings"
	size = Vector2i(560, 440)
	min_size = Vector2i(420, 340)
	visible = false
	close_requested.connect(hide)

func _ready() -> void:
	var margin := MarginContainer.new()
	margin.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	margin.add_theme_constant_override("margin_left", 16)
	margin.add_theme_constant_override("margin_top", 12)
	margin.add_theme_constant_override("margin_right", 16)
	margin.add_theme_constant_override("margin_bottom", 12)
	add_child(margin)

	var box := VBoxContainer.new()
	box.add_theme_constant_override("separation", 8)
	margin.add_child(box)

	var url_label := Label.new()
	url_label.text = "Server URL"
	box.add_child(url_label)
	url_edit = LineEdit.new()
	url_edit.placeholder_text = "https://your-server.example/dorf"
	url_edit.tooltip_text = "Dorf API URL. Environment DORF_API_URL overrides this saved value on launch."
	box.add_child(url_edit)

	var token_label := Label.new()
	token_label.text = "API token (optional)"
	box.add_child(token_label)
	token_edit = LineEdit.new()
	token_edit.secret = true
	token_edit.placeholder_text = "X-Dorf-Token value"
	box.add_child(token_edit)

	auto_open_check = CheckBox.new()
	auto_open_check.text = "Open the prompt window when a reply arrives"
	box.add_child(auto_open_check)
	notifications_check = CheckBox.new()
	notifications_check.text = "Desktop notification when a reply arrives while hidden"
	notifications_check.tooltip_text = "Opt in to notify-send (Linux), osascript (macOS), or PowerShell (Windows)."
	box.add_child(notifications_check)

	var buttons := HBoxContainer.new()
	buttons.add_theme_constant_override("separation", 8)
	box.add_child(buttons)
	test_button = Button.new()
	test_button.text = "Test connection"
	test_button.pressed.connect(_on_test_pressed)
	buttons.add_child(test_button)
	save_button = Button.new()
	save_button.text = "Save offline"
	save_button.pressed.connect(_on_save_pressed)
	buttons.add_child(save_button)
	about_button = Button.new()
	about_button.text = "About…"
	about_button.pressed.connect(func() -> void: about_requested.emit())
	buttons.add_child(about_button)
	close_button = Button.new()
	close_button.text = "Close"
	close_button.pressed.connect(hide)
	buttons.add_child(close_button)

	feedback_label = Label.new()
	feedback_label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	feedback_label.add_theme_color_override("font_color", Color(1.0, 0.42, 0.38, 1.0))
	feedback_label.visible = false
	box.add_child(feedback_label)

	details_label = Label.new()
	details_label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	details_label.add_theme_font_size_override("font_size", 12)
	box.add_child(details_label)

	version_label = Label.new()
	version_label.add_theme_font_size_override("font_size", 11)
	box.add_child(version_label)

func show_settings(url: String, token: String, details: String, auto_open: bool, version_text: String, notifications := false) -> void:
	url_edit.text = url
	token_edit.text = token
	details_label.text = details
	version_label.text = version_text
	auto_open_check.button_pressed = auto_open
	notifications_check.button_pressed = notifications
	set_feedback("")
	if not visible:
		popup_centered()
	else:
		show()

func set_feedback(message: String, is_error := false) -> void:
	feedback_label.text = message
	feedback_label.visible = not message.is_empty()
	feedback_label.add_theme_color_override(
		"font_color",
		Color(1.0, 0.42, 0.38, 1.0) if is_error else Color(0.7, 0.85, 0.72, 1.0)
	)

func show_testing() -> void:
	test_button.disabled = true
	set_feedback("Checking /api/health…")

func finish_test(message: String, ok: bool) -> void:
	test_button.disabled = false
	set_feedback(message, not ok)

func _on_test_pressed() -> void:
	test_requested.emit(url_edit.text.strip_edges(), token_edit.text)

func _on_save_pressed() -> void:
	saved.emit(url_edit.text.strip_edges(), token_edit.text, auto_open_check.button_pressed, notifications_check.button_pressed)
	hide()
