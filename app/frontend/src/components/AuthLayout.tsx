'use client';

import Sidebar from '@/components/Sidebar';
import Header from '@/components/Header';
import { useAuthStore } from '@/store/auth-store';
import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import apiClient from '@/lib/api-client';

export default function AuthLayout({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const isAuthenticated = useAuthStore((state) => state.isAuthenticated);
  const [ready, setReady] = useState(false);
  const [restoreError, setRestoreError] = useState('');
  const [retryCount, setRetryCount] = useState(0);

  useEffect(() => {
    let cancelled = false;

    const restoreSession = async () => {
      const token = localStorage.getItem('token');
      if (!token) {
        useAuthStore.getState().logout();
        router.replace('/login');
        setReady(true);
        return;
      }

      const authState = useAuthStore.getState();
      if (authState.isAuthenticated && authState.token === token) {
        setReady(true);
        return;
      }

      try {
        const { data: user } = await apiClient.get('/users/me');
        if (cancelled) return;
        useAuthStore.getState().setToken(token);
        useAuthStore.getState().setUser(user);
        setRestoreError('');
        setReady(true);
      } catch (err: any) {
        if (cancelled) return;
        if (err.response?.status === 401 || err.response?.status === 403) {
          useAuthStore.getState().logout();
          router.replace('/login');
          setReady(true);
          return;
        }
        setRestoreError('Could not verify your session. Check your connection and retry.');
        setReady(true);
      }
    };

    void restoreSession();
    return () => {
      cancelled = true;
    };
  }, [retryCount, router]);

  if (!ready) {
    return <div className="min-h-screen flex items-center justify-center">Loading...</div>;
  }

  if (restoreError) {
    return (
      <div className="min-h-screen flex flex-col items-center justify-center gap-3 p-6 text-center">
        <p className="text-gray-700">{restoreError}</p>
        <button
          onClick={() => {
            setReady(false);
            setRetryCount(count => count + 1);
          }}
          className="btn-primary text-sm"
        >
          Retry
        </button>
      </div>
    );
  }

  if (!isAuthenticated) {
    return null;
  }

  return (
    <div className="flex h-screen bg-gray-50">
      <Sidebar />
      <div className="flex-1 flex flex-col overflow-hidden">
        <Header />
        <main className="flex-1 overflow-y-auto p-6">{children}</main>
      </div>
    </div>
  );
}
