FROM node:22-alpine AS build
WORKDIR /app
ARG VITE_DEFAULT_LANGUAGE=ru
ENV VITE_DEFAULT_LANGUAGE=${VITE_DEFAULT_LANGUAGE}
COPY package*.json ./
RUN npm ci
COPY . .
RUN npm run build
FROM nginx:alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
