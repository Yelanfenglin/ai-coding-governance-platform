<script setup lang="ts">
import { ref } from "vue";
import { useRouter } from "vue-router";
import { login } from "./api";

const router = useRouter();
const email = ref("dev@example.com");
const password = ref("");
const error = ref("");
const busy = ref(false);

async function submit(): Promise<void> {
  busy.value = true;
  error.value = "";
  try {
    await login(email.value.trim(), password.value);
    await router.replace("/control/projects");
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <main class="control-login">
    <h1>控制台登录</h1>
    <p class="hint">A0a 多团队管控平台 · 团队隔离与审计</p>
    <form @submit.prevent="submit">
      <label>
        邮箱
        <input v-model="email" type="email" autocomplete="username" required />
      </label>
      <label>
        密码
        <input v-model="password" type="password" autocomplete="current-password" required />
      </label>
      <p v-if="error" class="error">{{ error }}</p>
      <button type="submit" :disabled="busy">{{ busy ? "登录中…" : "登录" }}</button>
    </form>
  </main>
</template>

<style scoped>
.control-login {
  max-width: 360px;
  margin: 12vh auto;
  padding: 24px;
  font-family: system-ui, sans-serif;
}
.hint {
  color: #666;
  font-size: 13px;
}
form {
  display: grid;
  gap: 12px;
}
label {
  display: grid;
  gap: 4px;
  font-size: 14px;
}
input {
  padding: 8px;
  border: 1px solid #ccc;
  border-radius: 6px;
}
button {
  padding: 10px;
  border: 0;
  border-radius: 6px;
  background: #1f6feb;
  color: #fff;
  cursor: pointer;
}
.error {
  color: #b42318;
  font-size: 13px;
}
</style>
