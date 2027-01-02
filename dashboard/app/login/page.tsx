import { login } from "../actions";
import { Flash } from "../Flash";

export default async function Login({ searchParams }: { searchParams: Promise<{ error?: string }> }) {
  const { error } = await searchParams;
  return (
    <form action={login} style={{ maxWidth: 420 }}>
      <h1>Log in</h1>
      <Flash error={error} />
      <label htmlFor="token">GitLab access token</label>
      <input id="token" name="token" type="password" autoComplete="off" required suppressHydrationWarning />
      <p><button>Log in</button></p>
      <p className="muted">The token is checked against the API and kept only in an httpOnly cookie.</p>
    </form>
  );
}
