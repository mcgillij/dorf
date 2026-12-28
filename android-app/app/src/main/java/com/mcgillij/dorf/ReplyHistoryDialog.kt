@file:Suppress("DEPRECATION")

package com.mcgillij.dorf

import android.app.AlertDialog
import android.app.Dialog
import android.app.DialogFragment
import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import android.widget.ArrayAdapter

/** Keep the list behind the open reply so Back returns to the same spot. */
class ReplyHistoryDialog : DialogFragment() {
    private var rows: ArrayAdapter<Answer>? = null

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
                val time = java.text.DateFormat.getDateTimeInstance(
                    java.text.DateFormat.SHORT, java.text.DateFormat.SHORT
                ).format(java.util.Date(stamp))
                getString(R.string.saved_at, time)
            }
            val message = (listOfNotNull(saved, selected.prompt, selected.text, selected.card?.let { getString(R.string.measured_at, it.checkedTime()) }) + readings).joinToString("\n\n")
            builder.setTitle(R.string.reply).setMessage(message)
                .setNeutralButton(R.string.follow_up) { _, _ ->
                    (fragmentManager.findFragmentByTag(LIST) as? DialogFragment)?.dismiss()
                    screen.followUp(selected)
                }
                .setPositiveButton(R.string.copy_reply) { _, _ -> screen.copyReply(selected.replyText()) }
            selected.prompt?.let { question ->
                val label = if (screen.isPinned(question)) R.string.unpin_question else R.string.pin_question
                builder.setNegativeButton(label) { _, _ -> screen.togglePin(question) }
            }
            return builder.create()
        }

        val adapter = object : ArrayAdapter<Answer>(builder.context, R.layout.recent_reply_row) {
            override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
                val row = convertView ?: LayoutInflater.from(context).inflate(R.layout.recent_reply_row, parent, false)
                val reply = requireNotNull(getItem(position))
                row.findViewById<TextView>(R.id.history_question).text = reply.prompt ?: getString(R.string.reply)
                row.findViewById<TextView>(R.id.history_excerpt).text = reply.text
                return row
            }
        }
        rows = adapter
        adapter.addAll(entries)
        return builder.setTitle(R.string.recent_replies)
            .setAdapter(adapter, null)
            .setNegativeButton(android.R.string.ok, null)
            .setNeutralButton(R.string.clear_history, null).create()
    }

    override fun onStart() {
        super.onStart()
        val adapter = rows ?: return
        val list = dialog as AlertDialog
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
                        adapter.remove(reply)
                        adapter.notifyDataSetChanged()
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

    internal fun updateRows(replies: List<Answer>) {
        rows?.apply {
            clear()
            addAll(replies)
        }
    }

    companion object {
        const val LIST = "recent_replies"
        private const val DETAIL = "saved_reply"
        private const val CONFIRM = "confirm_clear_replies"
        private const val REPLY_ID = "reply_id"
    }
}
