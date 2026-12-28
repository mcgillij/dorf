extends AnimatedSprite2D

var _dragging := false
var _moved := false
var _hovered := false
var _drag_offset := Vector2i.ZERO

func _input(event: InputEvent) -> void:
	if event is InputEventMouseButton:
		var mouse_event := event as InputEventMouseButton
		if mouse_event.button_index == MOUSE_BUTTON_RIGHT and mouse_event.pressed:
			EventBus.pet_menu_requested.emit()
			get_viewport().set_input_as_handled()
			return
		if mouse_event.button_index == MOUSE_BUTTON_LEFT:
			if mouse_event.pressed:
				_dragging = true
				_moved = false
				_drag_offset = DisplayServer.mouse_get_position() - get_window().position
			elif _dragging:
				_dragging = false
				if _moved:
					EventBus.pet_drag_finished.emit()
				else:
					EventBus.dorf_clicked.emit()
		return
	if event is InputEventMouseMotion:
		if _dragging:
			var target := DisplayServer.mouse_get_position() - _drag_offset
			var screen := DisplayServer.window_get_current_screen()
			var usable := DisplayServer.screen_get_usable_rect(screen)
			var window_size := get_window().size
			if usable.size.x > 0 and usable.size.y > 0:
				target.x = clampi(target.x, usable.position.x, maxi(usable.position.x, usable.position.x + usable.size.x - window_size.x))
				target.y = clampi(target.y, usable.position.y, maxi(usable.position.y, usable.position.y + usable.size.y - window_size.y))
			if target != get_window().position:
				if not _moved:
					_moved = true
					EventBus.pet_drag_started.emit()
				get_window().position = target
		else:
			_update_hover(get_local_mouse_position())

func is_local_point_over_pet(point: Vector2) -> bool:
	if sprite_frames == null:
		return false
	var texture := sprite_frames.get_frame_texture(animation, frame)
	if texture == null:
		return false
	var size := texture.get_size()
	var local_rect := Rect2(-size * 0.5, size)
	return local_rect.has_point(point)

func _update_hover(point: Vector2) -> void:
	var over := is_local_point_over_pet(point)
	if over == _hovered:
		return
	_hovered = over
	EventBus.pet_hover_changed.emit(_hovered)

func set_hovered(value: bool) -> void:
	if value == _hovered:
		return
	_hovered = value
	EventBus.pet_hover_changed.emit(_hovered)

func is_hovered() -> bool:
	return _hovered

func _notification(what: int) -> void:
	if what == NOTIFICATION_WM_MOUSE_EXIT and _hovered:
		_hovered = false
		EventBus.pet_hover_changed.emit(false)
