import { useState, type FormEvent } from 'react'
import { ArrowRight, KeyRound, LockKeyhole } from 'lucide-react'
import { getErrorMessage } from '../api'
import { BrandMark } from './ui/Brand'
import loginScene from '../assets/login-scene.png'

interface LoginScreenProps {
  onLogin: (username: string, password: string) => Promise<void>
  setup?: {
    allowed: boolean
    onCreate: (username: string, password: string) => Promise<void>
  }
}

export function LoginScreen({ onLogin, setup }: LoginScreenProps) {
  const isSetup = setup !== undefined
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [status, setStatus] = useState<'idle' | 'submitting'>('idle')
  const [error, setError] = useState<string | null>(null)

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (setup !== undefined && password !== confirm) {
      setError('Passwords do not match.')
      return
    }
    setStatus('submitting')
    setError(null)
    try {
      if (setup !== undefined) await setup.onCreate(username, password)
      else await onLogin(username, password)
    } catch (caught) {
      setError(getErrorMessage(caught))
      setStatus('idle')
    }
  }

  return (
    <main className="min-h-svh">
      <div className="grid min-h-svh lg:grid-cols-[0.9fr_1.1fr]">
        <section className="relative hidden overflow-hidden bg-panel-dark text-on-dark lg:flex">
          <img
            src={loginScene}
            alt=""
            aria-hidden="true"
            className="absolute inset-0 h-full w-full object-cover opacity-90"
          />
          <div
            aria-hidden="true"
            className="absolute inset-0 bg-gradient-to-b from-panel-dark/95 via-panel-dark/75 to-panel-dark/94"
          />
          <div className="relative flex w-full flex-col justify-between p-8 xl:p-10">
            <div className="flex items-center gap-2.5">
              <BrandMark inverted />
              <p className="text-[0.9375rem] font-semibold tracking-[-0.02em]">Retriv</p>
            </div>

            <div>
              <h1 className="text-3xl font-semibold leading-[1.15] tracking-[-0.03em] xl:text-4xl">
                {isSetup ? 'First access is explicit.' : 'Access is explicit.'}
                <br />
                {isSetup ? 'The administrator starts here.' : 'Context stays scoped.'}
              </h1>
              <p className="mt-4 max-w-md text-sm leading-6 text-on-dark-muted">
                {isSetup
                  ? 'Create the account that will manage users, workspace ownership, and retrieval boundaries.'
                  : 'Administer users, workspace ownership, and retrieval boundaries from one deliberate surface.'}
              </p>
            </div>

            <ol className="grid grid-cols-3 gap-4 border-t border-on-dark-line pt-6">
              {[
                ['01', 'Identity'],
                ['02', 'Membership'],
                ['03', 'Context'],
              ].map(([number, label]) => (
                <li key={number}>
                  <p className="font-mono text-eyebrow text-on-dark-accent">{number}</p>
                  <p className="mt-1.5 text-sm text-on-dark">{label}</p>
                </li>
              ))}
            </ol>
          </div>
        </section>

        <section className="flex items-center justify-center px-5 py-10 sm:px-10">
          <div className="w-full max-w-sm">
            <div className="mb-8 flex items-center gap-2.5 lg:hidden">
              <BrandMark />
              <p className="text-[0.9375rem] font-semibold tracking-[-0.02em] text-ink">Retriv</p>
            </div>

            <div className="flex h-10 w-10 items-center justify-center rounded-xl border border-line bg-sunken text-ink">
              <LockKeyhole aria-hidden="true" size={18} strokeWidth={1.65} />
            </div>
            <h2 className="mt-4 text-xl font-medium tracking-[-0.02em] text-ink">
              {isSetup ? 'Create the first administrator' : 'Sign in to the dashboard'}
            </h2>
            <p className="mt-2 text-sm leading-6 text-ink-muted">
              {isSetup
                ? 'No administrator exists yet. This account is created once, then used to create users and workspaces.'
                : 'Your workspace permissions are resolved from the current access policy after sign-in.'}
            </p>

            {setup !== undefined && !setup.allowed ? (
              <div className="mt-7 rounded-card border border-warn/30 bg-warn-soft p-4 text-sm leading-6 text-warn">
                Web setup is disabled. Set RETRIV_BOOTSTRAP_ADMIN_USERNAME and
                RETRIV_BOOTSTRAP_ADMIN_PASSWORD, then restart the API.
              </div>
            ) : (
              <form className="mt-7 space-y-4" onSubmit={handleSubmit}>
                <div>
                  <label className="label" htmlFor="username">
                    Username
                  </label>
                  <input
                    id="username"
                    name="username"
                    className="field"
                    value={username}
                    autoComplete="username"
                    autoFocus
                    required
                    maxLength={255}
                    onChange={(event) => setUsername(event.target.value)}
                  />
                </div>
                <div>
                  <label className="label" htmlFor="password">
                    Password
                  </label>
                  <div className="relative">
                    <KeyRound
                      aria-hidden="true"
                      className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-faint"
                      size={16}
                      strokeWidth={1.65}
                    />
                    <input
                      id="password"
                      name="password"
                      type="password"
                      className="field pl-9"
                      value={password}
                      autoComplete={isSetup ? 'new-password' : 'current-password'}
                      required
                      minLength={isSetup ? 12 : undefined}
                      onChange={(event) => setPassword(event.target.value)}
                    />
                  </div>
                  {isSetup ? (
                    <p className="mt-1.5 text-xs text-ink-muted">Minimum 12 characters.</p>
                  ) : null}
                </div>
                {isSetup ? (
                  <div>
                    <label className="label" htmlFor="confirm-password">
                      Confirm password
                    </label>
                    <input
                      id="confirm-password"
                      name="confirm-password"
                      type="password"
                      className="field"
                      value={confirm}
                      autoComplete="new-password"
                      required
                      minLength={12}
                      onChange={(event) => setConfirm(event.target.value)}
                    />
                  </div>
                ) : null}
                {error === null ? null : (
                  <p className="error-note" role="alert">
                    {error}
                  </p>
                )}
                <button
                  type="submit"
                  className="btn btn-primary w-full justify-between py-3"
                  disabled={status === 'submitting'}
                >
                  <span>
                    {status === 'submitting'
                      ? isSetup
                        ? 'Creating administrator…'
                        : 'Signing in…'
                      : isSetup
                        ? 'Create administrator'
                        : 'Continue'}
                  </span>
                  <ArrowRight aria-hidden="true" size={17} strokeWidth={1.65} />
                </button>
              </form>
            )}
            <p className="mt-6 border-t border-line pt-4 font-mono text-[0.65rem] leading-5 text-ink-faint">
              Sessions are kept in this browser and cleared when you sign out.
            </p>
          </div>
        </section>
      </div>
    </main>
  )
}
