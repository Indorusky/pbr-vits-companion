import { describe, it, expect, beforeEach } from 'vitest';
import { getStudentAcademicProfile, isDemoStudentAccount } from './academicData';

describe('New Student Data Isolation', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('gives newly created students clean zeroed academic data', () => {
    const newStudent = {
      id: 999,
      username: 'new_student_2026',
      name: 'New Student',
      roll_number: '2673A05099',
      department: 'Computer Science and Engineering (CSE)',
      semester: '1-1',
      year: '1st Year',
    };

    expect(isDemoStudentAccount(newStudent)).toBe(false);
    const profile = getStudentAcademicProfile(newStudent);

    expect(profile.cgpa).toBe(0);
    expect(profile.overallPercentage).toBe(0);
    expect(profile.completedSemestersCount).toBe(0);
    expect(profile.totalCreditsCompleted).toBe(0);
    expect(profile.academicStanding).toBe('New Enrollment (No Grades Yet)');
    expect(profile.semesters).toHaveLength(1);
    expect(profile.semesters[0].sgpa).toBe(0);
    expect(profile.semesters[0].subjects.every(s => s.total === 0 && s.grade === 'Pending')).toBe(true);
  });

  it('keeps demo academic data for demo student accounts', () => {
    const demoStudent = {
      id: 1,
      username: 'alex_johnson',
      name: 'Alex Johnson',
      roll_number: '2273A01001',
      department: 'Computer Science and Engineering (CSE)',
      semester: '3-1',
      year: '3rd Year',
    };

    expect(isDemoStudentAccount(demoStudent)).toBe(true);
    const profile = getStudentAcademicProfile(demoStudent);
    expect(profile.cgpa).toBeGreaterThan(0);
    expect(profile.semesters.length).toBeGreaterThan(1);
  });
});
