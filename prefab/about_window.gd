extends Window

signal update_check_requested
signal open_releases_requested

const RELEASES_URL := "https://github.com/mcgillij/dorf/releases"

var title_label: Label
var version_label: Label
var godot_label: Label
var details_label: Label
var license_label: Label
var update_status_label: Label
var check_updates_button: Button
var releases_button: Button
var close_button: Button

func _init() -> void:
	title = "About DORF"
	size = Vector2i(520, 380)
	min_size = Vector2i(400, 320)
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
	box.add_theme_constant_override("separation", 6)
	margin.add_child(box)

	title_label = Label.new()
	title_label.text = "DORF Desktop Pet"
	title_label.add_theme_font_size_override("font_size", 20)
	box.add_child(title_label)

	version_label = Label.new()
	box.add_child(version_label)

	godot_label = Label.new()
	godot_label.add_theme_font_size_override("font_size", 12)
	box.add_child(godot_label)

	license_label = Label.new()
	license_label.text = "License: MIT · Source: github.com/mcgillij/dorf"
	license_label.add_theme_font_size_override("font_size", 12)
	box.add_child(license_label)

	details_label = Label.new()
	details_label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	details_label.add_theme_font_size_override("font_size", 12)
	box.add_child(details_label)

	var buttons := HBoxContainer.new()
	buttons.add_theme_constant_override("separation", 8)
	box.add_child(buttons)
	check_updates_button = Button.new()
	check_updates_button.text = "Check for updates"
	check_updates_button.pressed.connect(func() -> void: update_check_requested.emit())
	buttons.add_child(check_updates_button)
	releases_button = Button.new()
	releases_button.text = "Releases page"
	releases_button.pressed.connect(func() -> void: open_releases_requested.emit())
	buttons.add_child(releases_button)
	close_button = Button.new()
	close_button.text = "Close"
	close_button.pressed.connect(hide)
	buttons.add_child(close_button)

	update_status_label = Label.new()
	update_status_label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	update_status_label.add_theme_font_size_override("font_size", 12)
	box.add_child(update_status_label)

func show_about(version_text: String, godot_version: String, details: String) -> void:
	version_label.text = version_text
	godot_label.text = "Godot %s" % godot_version
	details_label.text = details
	set_update_status("", true)
	if not visible:
		popup_centered()
	else:
		show()

func set_checking() -> void:
	check_updates_button.disabled = true
	set_update_status("Checking for updates…", true)

func finish_update_check(message: String, ok: bool) -> void:
	check_updates_button.disabled = false
	set_update_status(message, ok)

func set_update_status(message: String, ok := true) -> void:
	if update_status_label == null:
		return
	update_status_label.text = message
	update_status_label.add_theme_color_override(
		"font_color",
		Color(0.7, 0.85, 0.72, 1.0) if ok else Color(1.0, 0.42, 0.38, 1.0)
	)
