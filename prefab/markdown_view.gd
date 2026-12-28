extends Control
## Scrollable answer view that renders lightweight Markdown in a RichTextLabel
## while keeping the raw Markdown in `text` for Copy/history compatibility.

signal link_clicked(url: String)

const Markdown = preload("res://prefab/markdown.gd")

var rich_text: RichTextLabel
var _raw_text := ""

var text: String:
	get:
		return _raw_text
	set(value):
		set_text(value)


func _ready() -> void:
	_ensure_rich_text()
	custom_minimum_size = Vector2(0, 120)
	size_flags_vertical = Control.SIZE_EXPAND_FILL


func _ensure_rich_text() -> void:
	if rich_text != null:
		return
	rich_text = RichTextLabel.new()
	rich_text.name = "RenderedAnswer"
	rich_text.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	rich_text.bbcode_enabled = true
	rich_text.scroll_active = true
	rich_text.selection_enabled = true
	rich_text.context_menu_enabled = true
	rich_text.meta_underlined = true
	rich_text.add_theme_font_size_override("normal_font_size", 15)
	rich_text.add_theme_font_size_override("bold_font_size", 15)
	rich_text.add_theme_font_size_override("italics_font_size", 15)
	rich_text.add_theme_font_size_override("mono_font_size", 14)
	rich_text.add_theme_color_override("default_color", Color(1, 1, 1, 1))
	rich_text.meta_clicked.connect(_on_meta_clicked)
	add_child(rich_text)


func set_text(value: String) -> void:
	_raw_text = value
	tooltip_text = value
	_ensure_rich_text()
	rich_text.text = Markdown.to_bbcode(value)


func get_text() -> String:
	return _raw_text


func get_rendered_bbcode() -> String:
	_ensure_rich_text()
	return rich_text.text


func get_rendered_plain_text() -> String:
	_ensure_rich_text()
	return rich_text.get_parsed_text()


func _on_meta_clicked(meta: Variant) -> void:
	var url := str(meta).strip_edges()
	if url.begins_with("http://") or url.begins_with("https://"):
		link_clicked.emit(url)
