extends Window

signal copy_requested(index: int)
signal recover_requested(index: int)
signal clear_requested
signal export_requested

var entries: Array = []
var list: ItemList
var copy_button: Button
var recover_button: Button
var export_button: Button
var clear_button: Button
var summary_label: Label

func _init() -> void:
	title = "History"
	size = Vector2i(620, 460)
	min_size = Vector2i(420, 320)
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

	summary_label = Label.new()
	summary_label.add_theme_font_size_override("font_size", 12)
	box.add_child(summary_label)

	list = ItemList.new()
	list.size_flags_vertical = Control.SIZE_EXPAND_FILL
	list.select_mode = ItemList.SELECT_SINGLE
	list.item_selected.connect(_on_item_selected)
	box.add_child(list)

	var buttons := HBoxContainer.new()
	buttons.add_theme_constant_override("separation", 8)
	box.add_child(buttons)
	copy_button = Button.new()
	copy_button.text = "Copy"
	copy_button.disabled = true
	copy_button.pressed.connect(_on_copy_pressed)
	buttons.add_child(copy_button)
	recover_button = Button.new()
	recover_button.text = "Refresh from server"
	recover_button.tooltip_text = "Fetch this reply again by its saved request ID."
	recover_button.disabled = true
	recover_button.pressed.connect(_on_recover_pressed)
	buttons.add_child(recover_button)
	export_button = Button.new()
	export_button.text = "Export"
	export_button.tooltip_text = "Write this server's history to a JSON file."
	export_button.pressed.connect(func() -> void: export_requested.emit())
	buttons.add_child(export_button)
	clear_button = Button.new()
	clear_button.text = "Clear history"
	clear_button.pressed.connect(func() -> void: clear_requested.emit())
	buttons.add_child(clear_button)
	var close_button := Button.new()
	close_button.text = "Close"
	close_button.pressed.connect(hide)
	buttons.add_child(close_button)

func show_history(items: Array, server_label: String = "") -> void:
	set_entries(items)
	summary_label.text = "%d saved replies%s" % [entries.size(), (" · " + server_label) if not server_label.is_empty() else ""]
	if not visible:
		popup_centered()
	else:
		show()

func set_entries(items: Array) -> void:
	entries = items.duplicate(true)
	if list == null:
		return
	list.clear()
	for entry in entries:
		if not entry is Dictionary:
			continue
		var entry_dict: Dictionary = entry
		var prompt := str(entry_dict.get("prompt", ""))
		var text := str(entry_dict.get("text", ""))
		var stamp := int(entry_dict.get("time", 0))
		var when := Time.get_datetime_string_from_unix_time(stamp) if stamp > 0 else ""
		var header := ("[" + when + "] " if not when.is_empty() else "") + prompt
		if header.length() > 90:
			header = header.substr(0, 87) + "…"
		var answer := text.replace("\n", " ")
		if answer.length() > 140:
			answer = answer.substr(0, 137) + "…"
		list.add_item(header + "\n" + answer)
	if list.item_count == 0:
		summary_label.text = "No saved replies for this server yet."
	else:
		summary_label.text = "%d saved replies" % list.item_count
	_on_item_selected(-1)

func _selected_index() -> int:
	if list == null:
		return -1
	var selected := list.get_selected_items()
	return selected[0] if selected.size() > 0 else -1

func _on_item_selected(_index: int) -> void:
	var has_selection := _selected_index() >= 0 and _selected_index() < entries.size()
	if copy_button != null:
		copy_button.disabled = not has_selection
	if recover_button != null:
		recover_button.disabled = not has_selection or str(entries[_selected_index()].get("id", "")).is_empty()

func _on_copy_pressed() -> void:
	var index := _selected_index()
	if index >= 0 and index < entries.size():
		copy_requested.emit(index)

func _on_recover_pressed() -> void:
	var index := _selected_index()
	if index >= 0 and index < entries.size():
		recover_requested.emit(index)
