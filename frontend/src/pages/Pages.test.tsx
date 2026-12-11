import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import React from 'react';
import Events from './Events';
import Placements from './Placements';
import Quizzes from './Quizzes';

// Dynamic mock variables (prefixed with 'mock' so they can be accessed inside hoisted vi.mock)
const mockUser = {
  username: 'alex_johnson',
  role: 'student',
  year: '3rd Year',
  semester: '3-1',
};
let mockViewMode = 'student';

vi.mock('../context/AuthContext', () => ({
  useAuth: () => ({
    user: mockUser,
    viewMode: mockViewMode,
  }),
}));

describe('Events Component', () => {
  beforeEach(() => {
    localStorage.clear();
    mockViewMode = 'student';
  });

  afterEach(() => {
    cleanup();
  });

  it('starts empty when no events are posted, and renders posted events with entry fees', () => {
    render(<Events />);
    expect(screen.queryByText('CodeRed National AI Hackathon 2026')).toBeNull();
    cleanup();

    localStorage.setItem('campus_ai_events_v2', JSON.stringify([
      {
        id: 'e1',
        title: 'CodeRed National AI Hackathon 2026',
        category: 'Hackathon',
        date: 'Sep 10-12, 2026',
        location: 'Campus Auditorium & Labs',
        registered: false,
        maxAttendees: 500,
        description: '48-hour AI challenge.',
        bannerGradient: 'from-blue-600 to-cyan-500',
        entryFee: '$10'
      }
    ]));
    render(<Events />);
    expect(screen.getAllByText('CodeRed National AI Hackathon 2026').length).toBeGreaterThan(0);
    expect(screen.getByText('Fee: $10')).toBeDefined();
  });

  it('opens registration modal when clicking Register, fills details, and submits', () => {
    localStorage.setItem('campus_ai_events_v2', JSON.stringify([
      {
        id: 'e1',
        title: 'CodeRed National AI Hackathon 2026',
        category: 'Hackathon',
        date: 'Sep 10-12, 2026',
        location: 'Campus Auditorium & Labs',
        registered: false,
        maxAttendees: 500,
        description: '48-hour AI challenge.',
        bannerGradient: 'from-blue-600 to-cyan-500',
        entryFee: '$10'
      }
    ]));
    render(<Events />);
    
    const registerButtons = screen.getAllByText('Get Ticket / Register');
    fireEvent.click(registerButtons[0]);

    expect(screen.getByText('Event Registration')).toBeDefined();
    expect(screen.getByText('Entry Fee Required')).toBeDefined();

    const nameInput = screen.getByPlaceholderText('Enter your name');
    const branchInput = screen.getByPlaceholderText('e.g. Computer Science');
    const mobileInput = screen.getByPlaceholderText('e.g. +1 234-567-8900');

    fireEvent.change(nameInput, { target: { value: 'Jane Doe' } });
    fireEvent.change(branchInput, { target: { value: 'CSE' } });
    fireEvent.change(mobileInput, { target: { value: '123-456-7890' } });

    const submitButton = screen.getByRole('button', { name: /^(Pay & Register|Register)$/ });
    fireEvent.submit(submitButton.closest('form')!);

    expect(screen.queryByText('Event Registration')).toBeNull();
    
    const registeredButtons = screen.getAllByText('Registered');
    expect(registeredButtons.length).toBeGreaterThan(0);
  });
});

describe('Placements Component', () => {
  beforeEach(() => {
    localStorage.clear();
    mockViewMode = 'student';
  });

  afterEach(() => {
    cleanup();
  });

  it('starts empty when no jobs are posted, and renders posted job openings', () => {
    render(<Placements />);
    expect(screen.queryByText('Google DeepMind Technologies')).toBeNull();
    cleanup();

    localStorage.setItem('campus_ai_jobs', JSON.stringify([
      {
        id: 'job_1',
        company: 'Google DeepMind Technologies',
        role: 'Associate Software Engineer',
        package: '$145,000',
        location: 'Bengaluru',
        deadline: 'Sep 15, 2026',
        minCgpa: 7.0,
        eligibleBranches: ['All'],
        type: 'Full-Time',
        description: 'AI engineering role.',
        status: 'Open'
      }
    ]));
    render(<Placements />);
    expect(screen.getByText('Google DeepMind Technologies')).toBeDefined();
  });

  it('opens application modal when clicking Apply with Resume, fills details, and submits', async () => {
    localStorage.setItem('campus_ai_jobs', JSON.stringify([
      {
        id: 'job_1',
        company: 'Google DeepMind Technologies',
        role: 'Associate Software Engineer',
        package: '$145,000',
        location: 'Bengaluru',
        deadline: 'Sep 15, 2026',
        minCgpa: 7.0,
        eligibleBranches: ['All'],
        type: 'Full-Time',
        description: 'AI engineering role.',
        status: 'Open'
      }
    ]));
    const alertSpy = vi.spyOn(window, 'alert').mockImplementation(() => {});
    render(<Placements />);

    const applyButtons = screen.getAllByText('Apply with Resume');
    fireEvent.click(applyButtons[0]);

    expect(screen.getByText('Placement Application Request')).toBeDefined();

    const inputs = document.querySelectorAll('form input');
    fireEvent.change(inputs[0], { target: { value: 'Jane Doe' } });
    fireEvent.change(inputs[1], { target: { value: '22731A0501' } });
    fireEvent.change(inputs[2], { target: { value: 'jane@example.com' } });
    fireEvent.change(inputs[3], { target: { value: '123-456-7890' } });

    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(['dummy content'], 'resume.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [file] } });

    expect(screen.getByText('resume.pdf')).toBeDefined();

    const submitButton = screen.getByRole('button', { name: 'Submit Application Request' });
    fireEvent.submit(submitButton.closest('form')!);

    await waitFor(() => {
      expect(screen.queryByText('Placement Application Request')).toBeNull();
    });
    expect(alertSpy).toHaveBeenCalled();
    alertSpy.mockRestore();
  });
});

describe('Quizzes Component', () => {
  beforeEach(() => {
    localStorage.clear();
    mockViewMode = 'student';
  });

  afterEach(() => {
    cleanup();
  });

  it('filters quizzes to only show the student\'s respective year and semester', () => {
    localStorage.setItem('campus_ai_quizzes', JSON.stringify([
      {
        id: 'q1',
        subject: 'Computer Networks',
        title: 'TCP/IP Model & Routing Protocols',
        duration: '5 Minutes',
        year: '3rd Year',
        semester: '3-1',
        department: 'Computer Science and Engineering (CSE)',
        questions: [{ id: 1, text: 'Q1', options: ['A', 'B'], correctIdx: 0 }]
      },
      {
        id: 'q2',
        subject: 'DBMS',
        title: 'SQL, Normalization & ACID Transactions',
        duration: '5 Minutes',
        year: '2nd Year',
        semester: '2-1',
        department: 'Computer Science and Engineering (CSE)',
        questions: [{ id: 1, text: 'Q1', options: ['A', 'B'], correctIdx: 0 }]
      }
    ]));
    render(<Quizzes />);
    
    // Default student (Alex) is 3rd Year, 3-1.
    expect(screen.getByText('TCP/IP Model & Routing Protocols')).toBeDefined();
    expect(screen.queryByText('SQL, Normalization & ACID Transactions')).toBeNull();
  });

  it('shows all quizzes for faculty, allows uploading a quiz, and reflects for the student', async () => {
    localStorage.setItem('campus_ai_quizzes', JSON.stringify([
      {
        id: 'q1',
        subject: 'Computer Networks',
        title: 'TCP/IP Model & Routing Protocols',
        duration: '5 Minutes',
        year: '3rd Year',
        semester: '3-1',
        department: 'Computer Science and Engineering (CSE)',
        questions: [{ id: 1, text: 'Q1', options: ['A', 'B'], correctIdx: 0 }]
      },
      {
        id: 'q2',
        subject: 'DBMS',
        title: 'SQL, Normalization & ACID Transactions',
        duration: '5 Minutes',
        year: '2nd Year',
        semester: '2-1',
        department: 'Computer Science and Engineering (CSE)',
        questions: [{ id: 1, text: 'Q1', options: ['A', 'B'], correctIdx: 0 }]
      }
    ]));
    // 1. Render as faculty to upload the quiz
    mockViewMode = 'faculty';
    render(<Quizzes />);

    // Faculty should see all posted quizzes
    expect(screen.getByText('TCP/IP Model & Routing Protocols')).toBeDefined();
    expect(screen.getByText('SQL, Normalization & ACID Transactions')).toBeDefined();

    // Click "Create New Quiz" button
    const createButton = screen.getByRole('button', { name: /Create New Quiz/ });
    fireEvent.click(createButton);

    // Verify modal is open
    const submitBtn = screen.getByRole('button', { name: 'Publish Quiz' });
    expect(submitBtn).toBeDefined();

    // Fill new quiz fields
    const titleInput = screen.getByPlaceholderText('e.g. Deep Learning Transformer Architectures Quiz');
    fireEvent.change(titleInput, { target: { value: 'Database Management Basics' } });

    // Select Target Department, Academic Year, and Semester
    const selects = document.querySelectorAll('form select');
    fireEvent.change(selects[0], { target: { value: 'Computer Science and Engineering (CSE)' } });
    fireEvent.change(selects[1], { target: { value: '3rd Year' } });
    fireEvent.change(selects[2], { target: { value: '3-1' } });

    // Fill Q1 and Q2 details
    const q1TextInput = screen.getByPlaceholderText('Enter Question 1 text...');
    const q1OptA = screen.getByPlaceholderText('Option A (e.g. Self-Attention)');
    const q1OptB = screen.getByPlaceholderText('Option B (e.g. Recurrence)');
    const q2TextInput = screen.getByPlaceholderText('Enter Question 2 text...');
    const q2OptA = screen.getByPlaceholderText('Option A (e.g. True)');
    const q2OptB = screen.getByPlaceholderText('Option B (e.g. False)');
    fireEvent.change(q1TextInput, { target: { value: 'What does SQL stand for?' } });
    fireEvent.change(q1OptA, { target: { value: 'Structured Query Language' } });
    fireEvent.change(q1OptB, { target: { value: 'Simple Query List' } });
    fireEvent.change(q2TextInput, { target: { value: 'What is a primary key?' } });
    fireEvent.change(q2OptA, { target: { value: 'Unique row identifier' } });
    fireEvent.change(q2OptB, { target: { value: 'Duplicate index' } });

    // Submit form
    fireEvent.submit(submitBtn.closest('form')!);

    // Modal should close
    await waitFor(() => {
      expect(screen.queryByRole('button', { name: 'Publish Quiz' })).toBeNull();
    });

    // Faculty should now see the new quiz in the list
    expect(screen.getByText('Database Management Basics')).toBeDefined();

    // Clean up DOM and rerender as Student to verify filtering reflects the new quiz
    cleanup();
    mockViewMode = 'student';
    render(<Quizzes />);

    // Student should see 3-1 quiz AND the new "Database Management Basics" (both are 3rd Year, 3-1)
    expect(screen.getByText('TCP/IP Model & Routing Protocols')).toBeDefined();
    expect(screen.getByText('Database Management Basics')).toBeDefined();

    // Student should still NOT see other years' quizzes
    expect(screen.queryByText('SQL, Normalization & ACID Transactions')).toBeNull();
  });
});
