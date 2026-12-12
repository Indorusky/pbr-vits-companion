import React, { useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { MessageSquare, X, ArrowRight } from 'lucide-react';
import { useAuth } from '../context/AuthContext';
import { API_BASE_URL, getAuthHeaders } from '../config';

interface ChatNotificationToast {
  conversationId: number;
  senderName: string;
  senderRole: string;
  preview: string;
  unreadCount: number;
}

/**
 * Global pop-up notification banner for incoming student/faculty chat messages.
 * Polls `/faculty-chat/conversations` every 10 seconds when authenticated and
 * alerts the receiver whenever a new unread message arrives.
 */
const MessageNotificationBanner: React.FC = () => {
  const { user, isAuthenticated } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [toast, setToast] = useState<ChatNotificationToast | null>(null);
  const lastUnreadMapRef = useRef<Record<number, { count: number; updatedAt: string }>>({});
  const initializedRef = useRef(false);

  useEffect(() => {
    if (!isAuthenticated || !user) {
      lastUnreadMapRef.current = {};
      initializedRef.current = false;
      setToast(null);
      return;
    }

    const isFacultyOrAdmin = user.role === 'faculty' || user.role === 'admin';
    const chatPath = isFacultyOrAdmin ? '/student-messages' : '/faculty-chat';

    const checkUnreadMessages = async () => {
      try {
        const res = await fetch(`${API_BASE_URL}/faculty-chat/conversations`, {
          headers: getAuthHeaders()
        });
        if (!res.ok) return;
        const convs = await res.json();
        if (!Array.isArray(convs)) return;

        let newestToast: ChatNotificationToast | null = null;
        const nextMap: Record<number, { count: number; updatedAt: string }> = {};

        for (const c of convs) {
          const unread = isFacultyOrAdmin
            ? Number(c.unread_by_faculty || 0)
            : Number(c.unread_by_student || 0);
          const updatedAt = String(c.last_message_at || c.updated_at || '');
          nextMap[c.id] = { count: unread, updatedAt };

          const prev = lastUnreadMapRef.current[c.id];
          const hasNewUnread =
            unread > 0 &&
            (!initializedRef.current ||
              !prev ||
              unread > prev.count ||
              (updatedAt && updatedAt !== prev.updatedAt));

          if (hasNewUnread && !newestToast) {
            const senderName = isFacultyOrAdmin
              ? c.student?.name || c.student?.username || 'Student'
              : c.faculty?.name || c.faculty?.username || 'Faculty';
            newestToast = {
              conversationId: c.id,
              senderName,
              senderRole: isFacultyOrAdmin ? 'Student' : 'Faculty',
              preview: c.last_message_preview || 'Sent you a new message',
              unreadCount: unread
            };
          }
        }

        lastUnreadMapRef.current = nextMap;
        initializedRef.current = true;

        // Avoid popping up if user is already viewing the chat page
        if (newestToast && location.pathname !== chatPath) {
          setToast(newestToast);
        }
      } catch {
        // Silent background polling failure
      }
    };

    checkUnreadMessages();
    const timer = setInterval(checkUnreadMessages, 10000);
    return () => clearInterval(timer);
  }, [isAuthenticated, user, location.pathname]);

  useEffect(() => {
    if (!toast) return;
    const hideTimer = setTimeout(() => setToast(null), 12000);
    return () => clearTimeout(hideTimer);
  }, [toast]);

  if (!toast) return null;

  const targetRoute =
    user?.role === 'faculty' || user?.role === 'admin'
      ? '/student-messages'
      : '/faculty-chat';

  return (
    <div className="fixed top-4 right-4 z-50 max-w-sm w-[calc(100vw-2rem)] animate-in fade-in slide-in-from-top-3 duration-300">
      <div className="bg-slate-900 text-white rounded-2xl shadow-2xl border border-indigo-500/40 p-4 flex items-start gap-3">
        <div className="p-2.5 bg-indigo-600 rounded-xl shrink-0">
          <MessageSquare className="w-5 h-5 text-white" />
        </div>
        <div className="flex-1 min-w-0">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[10px] font-extrabold uppercase tracking-wider text-indigo-300">
              New {toast.senderRole} Message
            </span>
            <button
              onClick={() => setToast(null)}
              className="text-slate-400 hover:text-white transition-colors"
              aria-label="Dismiss message notification"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
          <p className="text-sm font-bold text-white truncate mt-0.5">{toast.senderName}</p>
          <p className="text-xs text-slate-300 line-clamp-2 mt-0.5">{toast.preview}</p>
          <button
            onClick={() => {
              setToast(null);
              navigate(targetRoute);
            }}
            className="mt-2.5 inline-flex items-center gap-1.5 text-xs font-bold text-indigo-300 hover:text-indigo-200 transition-colors"
          >
            <span>Open Chat</span>
            <ArrowRight className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </div>
  );
};

export default MessageNotificationBanner;
