import type { RouteRecordRaw } from "vue-router";

export const routes: RouteRecordRaw[] = [
  {
    path: "/",
    name: "workspace",
    component: () => import("../views/AgentWorkspace.vue"),
  },
  {
    path: "/control/login",
    name: "control-login",
    component: () => import("../control/ControlLogin.vue"),
  },
  {
    path: "/control/projects",
    name: "control-projects",
    component: () => import("../control/ControlProjects.vue"),
  },
  {
    path: "/control/admin",
    name: "control-admin",
    component: () => import("../control/ControlAdmin.vue"),
  },
  {
    path: "/control/tickets/:teamId/:ticketId",
    name: "control-ticket",
    component: () => import("../control/ControlTicket.vue"),
  },
];
