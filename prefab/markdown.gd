extends RefCounted
## Lightweight Markdown-to-BBCode converter for Godot's RichTextLabel.
## Supports headings, bold, italic, strikethrough, inline code, fenced code
## blocks, bullet/numbered lists, blockquotes, horizontal rules and links.
## All literal text is escaped before wrapping in BBCode so model or server
## output cannot inject BBCode tags.

const CODE_BG := "#2b3140"
const CODE_FG := "#f0d68a"
const MUTED_FG := "#9aa4b2"
const HEADING_SIZES := [22, 20, 18, 16, 15, 15]


static func escape_bbcode(text: String) -> String:
	var out := ""
	for index in range(text.length()):
		var character := text.substr(index, 1)
		if character == "[":
			out += "[lb]"
		elif character == "]":
			out += "[rb]"
		else:
			out += character
	return out


static func _compile(pattern: String) -> RegEx:
	var regex := RegEx.new()
	regex.compile(pattern)
	return regex


static func _first_token(text: String, pos: int, patterns: Array) -> Dictionary:
	var best := {}
	for index in range(patterns.size()):
		var regex: RegEx = patterns[index]["regex"]
		var found := regex.search(text, pos)
		if found == null:
			continue
		if best.is_empty() or found.get_start() < int(best["start"]):
			best = {
				"start": found.get_start(),
				"end": found.get_end(),
				"match": found,
				"kind": patterns[index]["kind"],
			}
	return best


static func _inline_to_bbcode(text: String) -> String:
	var patterns := [
		{"regex": _compile("`([^`\\n]+)`"), "kind": "code"},
		{"regex": _compile("\\[([^\\]\\n]+)\\]\\((https?://[^\\s<>\"')\\]]+)\\)"), "kind": "link"},
		{"regex": _compile("\\*\\*([^*\\n]+)\\*\\*"), "kind": "bold"},
		{"regex": _compile("__([^_\\n]+)__"), "kind": "bold"},
		{"regex": _compile("~~([^~\\n]+)~~"), "kind": "strike"},
		{"regex": _compile("\\*([^*\\n]+)\\*"), "kind": "italic"},
		{"regex": _compile("_([^_\\n]+)_"), "kind": "italic"},
		{"regex": _compile("https?://[^\\s<>\"'\\])]+"), "kind": "url"},
	]
	var out := ""
	var pos := 0
	var length := text.length()
	while pos < length:
		# Backslash escapes a Markdown punctuation character.
		if text.substr(pos, 1) == "\\" and pos + 1 < length:
			var next_char := text.substr(pos + 1, 1)
			if "\\`*_{}[]()#+-.!~".contains(next_char):
				out += escape_bbcode(next_char)
				pos += 2
				continue
		var token := _first_token(text, pos, patterns)
		if token.is_empty():
			out += escape_bbcode(text.substr(pos))
			break
		var start := int(token["start"])
		var end := int(token["end"])
		if start > pos:
			out += escape_bbcode(text.substr(pos, start - pos))
		var found_match: RegExMatch = token["match"]
		var matched := found_match.get_string()
		match token["kind"]:
			"code":
				var body := found_match.get_string(1)
				out += "[bgcolor=%s][color=%s][code]%s[/code][/color][/bgcolor]" % [
					CODE_BG, CODE_FG, escape_bbcode(body)
				]
			"link":
				var label := found_match.get_string(1)
				var url := found_match.get_string(2)
				out += "[url=%s]%s[/url]" % [escape_bbcode(url), _inline_to_bbcode(label)]
			"bold":
				out += "[b]%s[/b]" % _inline_to_bbcode(found_match.get_string(1))
			"italic":
				out += "[i]%s[/i]" % _inline_to_bbcode(found_match.get_string(1))
			"strike":
				out += "[s]%s[/s]" % _inline_to_bbcode(found_match.get_string(1))
			"url":
				var url := matched
				var trailing := ""
				while not url.is_empty() and ".,;:!?".contains(url.substr(url.length() - 1, 1)):
					trailing = url.substr(url.length() - 1, 1) + trailing
					url = url.substr(0, url.length() - 1)
				if url.is_empty():
					out += escape_bbcode(matched)
				else:
					out += "[url=%s]%s[/url]%s" % [
						escape_bbcode(url), escape_bbcode(url), escape_bbcode(trailing)
					]
		pos = end
	return out


static func to_bbcode(markdown: String) -> String:
	var normalized := markdown.replace("\r\n", "\n").replace("\r", "\n")
	var lines := normalized.split("\n", true)
	var out: Array[String] = []
	var in_code := false
	var fence := ""
	var code_lines: Array[String] = []
	var index := 0
	while index < lines.size():
		var line: String = lines[index]
		var stripped := line.strip_edges()
		if not in_code and (stripped.begins_with("```") or stripped.begins_with("~~~")):
			in_code = true
			fence = stripped.substr(0, 3)
			code_lines.clear()
			index += 1
			continue
		if in_code:
			if stripped.begins_with(fence):
				in_code = false
				out.append("[bgcolor=%s][code]%s[/code][/bgcolor]" % [
					CODE_BG, escape_bbcode("\n".join(code_lines))
				])
				code_lines.clear()
			else:
				code_lines.append(line)
			index += 1
			continue
		if stripped.is_empty():
			out.append("")
			index += 1
			continue
		# ATX headings (# through ######).
		var heading_level := 0
		while heading_level < 6 and heading_level < line.length() and line.substr(heading_level, 1) == "#":
			heading_level += 1
		if heading_level > 0 and line.substr(heading_level, 1) == " ":
			var heading_text := line.substr(heading_level + 1).strip_edges()
			if not heading_text.is_empty():
				out.append("[font_size=%d][b]%s[/b][/font_size]" % [
					HEADING_SIZES[heading_level - 1], _inline_to_bbcode(heading_text)
				])
				index += 1
				continue
		# Horizontal rules.
		if stripped in ["---", "***", "___"]:
			out.append("[color=%s]────────────────────[/color]" % MUTED_FG)
			index += 1
			continue
		# Blockquote lines.
		if line.begins_with(">"):
			var quote := line.substr(1)
			if quote.begins_with(" "):
				quote = quote.substr(1)
			out.append("[color=%s]│ %s[/color]" % [MUTED_FG, _inline_to_bbcode(quote)])
			index += 1
			continue
		# Bullet and numbered list items with indentation.
		var leading := line.length() - line.lstrip(" \t").length()
		var body := line.substr(leading)
		var depth := int(leading / 2)
		if body.begins_with("- ") or body.begins_with("* ") or body.begins_with("+ "):
			var bullet := "• " if depth == 0 else "◦ "
			out.append("%s%s%s" % ["  ".repeat(depth), bullet, _inline_to_bbcode(body.substr(2))])
			index += 1
			continue
		var digits := 0
		while digits < body.length() and body.substr(digits, 1) >= "0" and body.substr(digits, 1) <= "9":
			digits += 1
		if digits > 0 and digits + 1 < body.length() and body.substr(digits, 1) in [".", ")"] and body.substr(digits + 1, 1) == " ":
			out.append("%s%s %s" % [
				"  ".repeat(depth), body.substr(0, digits + 1),
				_inline_to_bbcode(body.substr(digits + 2)),
			])
			index += 1
			continue
		out.append(_inline_to_bbcode(line))
		index += 1
	if in_code and not code_lines.is_empty():
		out.append("[bgcolor=%s][code]%s[/code][/bgcolor]" % [
			CODE_BG, escape_bbcode("\n".join(code_lines))
		])
	return "\n".join(out)


static func plain_text(markdown: String) -> String:
	# Rendered plain text is useful for tooltips and compact history previews.
	var rtl := RichTextLabel.new()
	rtl.bbcode_enabled = true
	rtl.text = to_bbcode(markdown)
	var parsed := rtl.get_parsed_text()
	rtl.free()
	return parsed
