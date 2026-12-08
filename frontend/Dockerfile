# scripts/check-node.mjs 卡 >=22.12.0 <23，其他大版本构建会被拒
FROM node:22-alpine AS build

# 依赖走阿里镜像。package-lock.json 里 230 条 resolved 全是 registry.npmjs.org，
# npm 10 的 replace-registry-host 默认就是 npmjs —— 宿主是官方源的会被改写到这里，
# 所以换源不用重生成 lock（和 pip 那个坑不一样，npm 的 lock 写死了下载地址）
ENV npm_config_registry=https://registry.npmmirror.com

WORKDIR /build

# package.json 里挂了 preinstall（node scripts/check-node.mjs），所以装依赖之前
# scripts/ 必须已经在镜像里——只 COPY 两个 json 会让 npm ci 在 20 秒后报 MODULE_NOT_FOUND
COPY package.json package-lock.json ./
COPY scripts ./scripts
RUN npm ci --no-audit --no-fund

COPY . .
RUN npm run build

FROM nginx:1.27-alpine

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /build/dist /usr/share/nginx/html

EXPOSE 80
