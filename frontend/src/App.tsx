import { BrowserRouter as Router, Routes, Route, Navigate } from 'react-router-dom';
import { AuthProvider, useAuth } from './context/AuthContext';
import Sidebar, { MobileBottomNav } from './components/Sidebar';
import AttendanceNotificationBanner from './components/AttendanceNotificationBanner';
import MessageNotificationBanner from './components/MessageNotificationBanner';
import Login from './pages/Login';
import Dashboard from './pages/Dashboard';
import Chatbot from './pages/Chatbot';
import FacultyDashboard from './pages/FacultyDashboard';
import AdminDashboard from './pages/AdminDashboard';
import Profile from './pages/Profile';
import Settings from './pages/Settings';
import StudyMaterials from './pages/StudyMaterials';

// New Pages
import Timetable from './pages/Timetable';
import Attendance from './pages/Attendance';
import Marks from './pages/Marks';
import Assignments from './pages/Assignments';
import Quizzes from './pages/Quizzes';
import Events from './pages/Events';
import Placements from './pages/Placements';
import Notifications from './pages/Notifications';
import Announcements from './pages/Announcements';
import ManageStudents from './pages/ManageStudents';
import ManageUsers from './pages/ManageUsers';
import ManageDepartments from './pages/ManageDepartments';
import AcademicHistory from './pages/AcademicHistory';
import AcademicHealth from './pages/AcademicHealth';
import FacultyChat from './pages/FacultyChat';
import StudentMessages from './pages/StudentMessages';
import FacultyExaminations from './pages/FacultyExaminations';

const ProtectedRoute = ({ children, allowedRoles }: { children: React.ReactNode, allowedRoles?: string[] }) => {
  const { isAuthenticated, user } = useAuth();
  
  if (!isAuthenticated) return <Navigate to="/login" replace />;
  
  // Admin bypass
  if (user?.role === 'admin') return <>{children}</>;
  
  if (allowedRoles && user?.role && !allowedRoles.includes(user.role)) {
    // If role is not allowed, redirect to default dashboards
    if (user.role === 'faculty') return <Navigate to="/faculty-dashboard" replace />;
    return <Navigate to="/profile" replace />;
  }
  
  return <>{children}</>;
};

function AppRoutes() {
  const { isAuthenticated, user } = useAuth();

  return (
    <Routes>
      <Route 
        path="/login" 
        element={
          isAuthenticated 
            ? (user?.role === 'admin' 
                ? <Navigate to="/admin-dashboard" replace /> 
                : (user?.role === 'faculty' 
                    ? <Navigate to="/faculty-dashboard" replace /> 
                    : <Navigate to="/dashboard" replace />))
            : <Login />
        } 
      />
      
      <Route
        path="*"
        element={
          <ProtectedRoute>
            <div className="flex flex-col md:flex-row h-[100dvh] bg-slate-50 text-slate-900 overflow-hidden">
              <Sidebar />
              <div className="flex-1 flex flex-col min-h-0 min-w-0 bg-slate-50 overflow-hidden">
                <main className="flex-1 min-h-0 overflow-y-auto overflow-x-hidden bg-slate-50 relative pb-6 md:pb-8">
                  <AttendanceNotificationBanner />
                  <MessageNotificationBanner />
                  {isAuthenticated && user && user.role === 'student' && (
                    <div className="bg-white/85 backdrop-blur-sm border-b border-slate-200/80 px-4 md:px-8 py-2.5 flex flex-wrap items-center justify-between gap-2 shrink-0 select-none">
                      <div className="flex items-center gap-2">
                        <span className="w-2 h-2 rounded-full bg-blue-600 animate-pulse"></span>
                        <span className="text-[11px] font-bold uppercase text-slate-500 tracking-wider">Student Console</span>
                      </div>
                      <div className="text-xs font-semibold text-slate-700 bg-slate-100/80 border border-slate-200/80 px-3 py-1 rounded-full flex items-center gap-3 flex-wrap">
                        <span>
                          <span className="text-slate-500">Name:</span> <span className="text-slate-900 font-bold">{user.name || user.username}</span>
                        </span>
                        <span className="hidden sm:inline text-slate-300">•</span>
                        <span>
                          <span className="text-slate-500">Roll:</span> <span className="text-slate-900 font-bold">{user.roll_number || '2373A01001'}</span>
                        </span>
                      </div>
                    </div>
                  )}
                  <div className="flex-1 min-h-0 relative">
                    <Routes>
                      {/* Common Routes */}
                      <Route path="/profile" element={<Profile />} />
                      <Route path="/settings" element={<Settings />} />

                      {/* Student Routes */}
                      <Route path="/dashboard" element={<ProtectedRoute allowedRoles={['student']}><Dashboard /></ProtectedRoute>} />
                      <Route path="/academic-health" element={<ProtectedRoute allowedRoles={['student']}><AcademicHealth /></ProtectedRoute>} />
                      <Route path="/timetable" element={<ProtectedRoute allowedRoles={['student', 'faculty', 'admin']}><Timetable /></ProtectedRoute>} />
                      <Route path="/attendance" element={<ProtectedRoute allowedRoles={['student']}><Attendance /></ProtectedRoute>} />
                      <Route path="/marks" element={<ProtectedRoute allowedRoles={['student']}><Marks /></ProtectedRoute>} />
                      <Route path="/history" element={<ProtectedRoute allowedRoles={['student']}><AcademicHistory /></ProtectedRoute>} />
                      <Route path="/assignments" element={<ProtectedRoute allowedRoles={['student', 'faculty']}><Assignments /></ProtectedRoute>} />
                      <Route path="/study" element={<StudyMaterials />} />
                      <Route path="/events" element={<ProtectedRoute allowedRoles={['student']}><Events /></ProtectedRoute>} />
                      <Route path="/placements" element={<ProtectedRoute allowedRoles={['student', 'faculty', 'admin']}><Placements /></ProtectedRoute>} />
                      <Route path="/faculty-chat" element={<ProtectedRoute allowedRoles={['student', 'admin']}><FacultyChat /></ProtectedRoute>} />
                      <Route path="/chat" element={<ProtectedRoute allowedRoles={['student']}><Chatbot /></ProtectedRoute>} />
                      <Route path="/quizzes" element={<Quizzes />} />
                      <Route path="/notifications" element={<ProtectedRoute allowedRoles={['student']}><Notifications /></ProtectedRoute>} />
                      <Route path="/announcements" element={<Announcements />} />

                      {/* Faculty Routes */}
                      <Route path="/faculty-dashboard" element={<ProtectedRoute allowedRoles={['faculty', 'admin']}><FacultyDashboard /></ProtectedRoute>} />
                      <Route path="/faculty-examinations" element={<ProtectedRoute allowedRoles={['faculty', 'admin']}><FacultyExaminations /></ProtectedRoute>} />
                      <Route path="/student-messages" element={<ProtectedRoute allowedRoles={['faculty', 'admin']}><StudentMessages /></ProtectedRoute>} />
                      <Route path="/manage-students" element={<ProtectedRoute allowedRoles={['faculty', 'admin']}><ManageStudents /></ProtectedRoute>} />
                      
                      {/* Admin Routes */}
                      <Route path="/admin-dashboard" element={<ProtectedRoute allowedRoles={['admin']}><AdminDashboard /></ProtectedRoute>} />
                      <Route path="/manage-users" element={<ProtectedRoute allowedRoles={['admin']}><ManageUsers /></ProtectedRoute>} />
                      <Route path="/manage-departments" element={<ProtectedRoute allowedRoles={['admin']}><ManageDepartments /></ProtectedRoute>} />

                      {/* Fallback */}
                      <Route 
                        path="*" 
                        element={
                          <Navigate 
                            to={
                              user?.role === 'admin' 
                                ? "/admin-dashboard" 
                                : (user?.role === 'faculty' 
                                    ? "/faculty-dashboard" 
                                    : "/dashboard")
                            } 
                            replace 
                          />
                        } 
                      />
                    </Routes>
                  </div>
                </main>
                {/* Independent Mobile Footer Navigation Section */}
                <MobileBottomNav />
              </div>
            </div>
          </ProtectedRoute>
        }
      />
    </Routes>
  );
}

function App() {
  return (
    <AuthProvider>
      <Router>
        <AppRoutes />
      </Router>
    </AuthProvider>
  );
}

export default App;
