@file:Suppress("DEPRECATION")

package com.mcgillij.dorf

import android.app.AlertDialog
import android.app.Dialog
import android.app.DialogFragment
import android.os.Bundle
import android.text.Editable
import android.text.TextWatcher
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.ArrayAdapter
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import java.text.DateFormat
import java.util.Date

/** Keep the list behind the open reply so Back returns to the same spot. */
class ReplyHistoryDialog : DialogFragment() {
    private var rows: ArrayAdapter<Answer>? = null
    private var allEntries: List<Answer> = emptyList()
    private var query: String = ""

    override fun onCreateDialog(savedInstanceState: Bundle?): Dialog {
        val screen = activity as MainActivity
        val builder = AlertDialog.Builder(screen)
        if (tag == CONFIRM) {
            return builder.setMessage(R.string.clear_history_confirm)
                .setNegativeButton(android.R.string.cancel, null)
                .setPositiveButton(R.string.clear_history) { _, _ ->
                    if (screen.clearReplyHistory()) {
                        (fragmentManager.findFragmentByTag(LIST) as? DialogFragment)?.dismiss()
                    }
                }.create()
        }

        // Another window can change the saved connection while this screen remains open.
        val entries = screen.recentReplies()
        val selected = entries.find { it.id == arguments?.getString(REPLY_ID) }
        if (selected != null) {
            val readings = selected.card?.rows.orEmpty().map { "${it.label}: ${it.detail}" }
            val saved = selected.savedAt.takeIf { it > 0 }?.let { stamp ->
                val time = DateFormat.getDateTimeInstance(
                    DateFormat.SHORT, DateFormat.SHORT
                ).format(Date(stamp))
                getString(R.string.saved_at, time)
            }
            val message = (listOfNotNull(saved, selected.prompt, selected.text, selected.card?.let { getString(R.string.measured_at, it.checkedTime()) }) + readings).joinToString("\n\n")
            val actions = LayoutInflater.from(builder.context).inflate(R.layout.history_actions, null)
            builder.setTitle(R.string.reply).setMessage(message)
                .setView(actions)
                .setNeutralButton(R.string.follow_up) { _, _ ->
                    (fragmentManager.findFragmentByTag(LIST) as? DialogFragment)?.dismiss()
                    screen.followUp(selected)
                }
                .setPositiveButton(R.string.copy_reply) { _, _ -> screen.copyReply(selected.replyText()) }
            selected.prompt?.let { question ->
                val label = if (screen.isPinned(question)) R.string.unpin_question else R.string.pin_question
                builder.setNegativeButton(label) { _, _ -> screen.togglePin(question) }
            }
            val dialog = builder.create()
            actions.findViewById<View>(R.id.history_share).setOnClickListener {
                screen.shareReply(selected.replyText())
                dialog.dismiss()
            }
            actions.findViewById<View>(R.id.history_replay).setOnClickListener {
                dialog.dismiss()
                screen.replaySavedReply(selected)
            }
            actions.findViewById<View>(R.id.history_delete).setOnClickListener {
                dialog.dismiss()
                screen.deleteReply(selected.id)
                (fragmentManager.findFragmentByTag(LIST) as? ReplyHistoryDialog)?.updateRows(screen.recentReplies())
            }
            return dialog
        }

        val adapter = object : ArrayAdapter<Answer>(builder.context, R.layout.recent_reply_row) {
            override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
                val row = convertView ?: LayoutInflater.from(context).inflate(R.layout.recent_reply_row, parent, false)
                val reply = requireNotNull(getItem(position))
                row.findViewById<TextView>(R.id.history_question).text = reply.prompt ?: getString(R.string.reply)
                row.findViewById<TextView>(R.id.history_excerpt).text = reply.text
                val saved = row.findViewById<TextView>(R.id.history_time)
                saved.text = reply.savedAt.takeIf { it > 0 }?.let { stamp ->
                    val time = DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT).format(Date(stamp))
                    getString(R.string.saved_at, time)
                }.orEmpty()
                saved.visibility = if (saved.text.isEmpty()) View.GONE else View.VISIBLE
                return row
            }
        }
        rows = adapter
        allEntries = entries
        adapter.addAll(entries)

        val header = LinearLayout(builder.context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 20, 48, 4)
        }
        header.addView(TextView(builder.context, null, 0, R.style.Heading).apply {
            text = getString(R.string.recent_replies)
        })
        val search = EditText(builder.context).apply {
            id = R.id.history_search
            hint = getString(R.string.search_history)
            contentDescription = getString(R.string.search_history)
            isSingleLine = true
            setSaveEnabled(false)
        }
        search.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(s: Editable?) {
                query = s?.toString().orEmpty().trim()
                applyFilter()
            }
        })
        header.addView(search)
        return builder.setCustomTitle(header)
            .setAdapter(adapter, null)
            .setNegativeButton(android.R.string.ok, null)
            .setNeutralButton(R.string.clear_history, null).create()
    }

    override fun onStart() {
        super.onStart()
        val list = dialog as? AlertDialog ?: return
        (activity as? MainActivity)?.applyDialogSizing(list)
        val adapter = rows ?: return
        list.listView.setOnItemClickListener { _, _, position, _ ->
            val replyId = adapter.getItem(position)?.id ?: return@setOnItemClickListener
            val detail = ReplyHistoryDialog().apply {
                arguments = Bundle().apply { putString(REPLY_ID, replyId) }
            }
            detail.show(fragmentManager, DETAIL)
        }
        list.listView.setOnItemLongClickListener { _, _, position, _ ->
            val reply = adapter.getItem(position) ?: return@setOnItemLongClickListener false
            AlertDialog.Builder(activity as MainActivity)
                .setTitle(R.string.delete_reply_title)
                .setMessage(R.string.delete_reply_message)
                .setPositiveButton(R.string.delete_server) { _, _ ->
                    if ((activity as MainActivity).deleteReply(reply.id)) {
                        allEntries = allEntries.filter { it.id != reply.id }
                        applyFilter()
                    }
                }
                .setNegativeButton(android.R.string.cancel, null)
                .show()
            true
        }
        list.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener {
            ReplyHistoryDialog().show(fragmentManager, CONFIRM)
        }
    }

    private fun applyFilter() {
        val adapter = rows ?: return
        val filtered = if (query.isEmpty()) allEntries else allEntries.filter { reply ->
            reply.text.contains(query, ignoreCase = true) ||
                reply.prompt?.contains(query, ignoreCase = true) == true
        }
        adapter.clear()
        adapter.addAll(filtered)
        adapter.notifyDataSetChanged()
    }

    internal fun updateRows(replies: List<Answer>) {
        allEntries = replies
        applyFilter()
    }

    companion object {
        const val LIST = "recent_replies"
        private const val DETAIL = "saved_reply"
        private const val CONFIRM = "confirm_clear_replies"
        private const val REPLY_ID = "reply_id"
    }
}
