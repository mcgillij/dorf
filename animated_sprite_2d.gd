extends AnimatedSprite2D

var _dragging := false
var _moved := false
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
	if event is InputEventMouseMotion and _dragging:
		var target := DisplayServer.mouse_get_position() - _drag_offset
		var screen := DisplayServer.window_get_current_screen()
		var usable := DisplayServer.screen_get_usable_rect(screen)
		var window_size := get_window().size
		if usable.size.x > 0 and usable.size.y > 0:
			target.x = clampi(target.x, usable.position.x, maxi(usable.position.x, usable.position.x + usable.size.x - window_size.x))
			target.y = clampi(target.y, usable.position.y, maxi(usable.position.y, usable.position.y + usable.size.y - window_size.y))
		if target != get_window().position:
			_moved = true
			get_window().position = target
