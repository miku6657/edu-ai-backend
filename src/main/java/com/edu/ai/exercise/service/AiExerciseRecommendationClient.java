package com.edu.ai.exercise.service;

import com.edu.ai.common.BusinessException;
import com.edu.ai.exercise.dto.StudentExerciseRecommendationVO.Recommendation;
import com.edu.ai.system.service.UserModelResolver;
import com.edu.ai.system.service.UserModelResolver.UserModelConfig;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;

import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

@Component
public class AiExerciseRecommendationClient {

    private final ObjectMapper objectMapper;

    private final UserModelResolver modelResolver;

    private final HttpClient httpClient;

    private final String serviceUrl;

    private final String internalKey;

    public AiExerciseRecommendationClient(
            ObjectMapper objectMapper,
            UserModelResolver modelResolver,

            @Value("${ai.service.url}")
            String serviceUrl,

            @Value("${ai.service.internal-key}")
            String internalKey) {

        this.objectMapper = objectMapper;

        this.modelResolver = modelResolver;

        this.serviceUrl =
                serviceUrl.replaceAll("/+$", "");

        this.internalKey = internalKey;

        this.httpClient = HttpClient.newBuilder()
                .version(HttpClient.Version.HTTP_1_1)
                .connectTimeout(Duration.ofSeconds(5))
                .build();
    }

    /**
     * 调用Python AI服务，对候选练习进行智能推荐。
     */
    public List<Recommendation> recommend(
            Long studentId,
            List<Recommendation> candidates,
            int maxRecommendations) {

        if (candidates == null || candidates.isEmpty()) {
            return List.of();
        }

        UserModelConfig model =
                modelResolver.resolveChatModel(studentId);

        try {

            Map<String, Object> body =
                    new LinkedHashMap<>();

            body.put("model", model.chatModel());

            body.put("api_key", model.chatApiKey());

            body.put("base_url", model.chatBaseUrl());

            body.put(
                    "max_recommendations",
                    maxRecommendations
            );

            List<Map<String, Object>> candidateItems =
                    new ArrayList<>();

            Map<String, Recommendation> candidateMap =
                    new LinkedHashMap<>();

            for (Recommendation candidate : candidates) {

                candidateMap.put(
                        candidate.exerciseId(),
                        candidate
                );

                Map<String, Object> item =
                        new LinkedHashMap<>();

                item.put(
                        "exerciseId",
                        candidate.exerciseId()
                );

                item.put(
                        "courseId",
                        candidate.courseId()
                );

                item.put(
                        "courseName",
                        candidate.courseName()
                );

                item.put(
                        "title",
                        candidate.title()
                );

                item.put(
                        "difficulty",
                        candidate.difficulty()
                );

                item.put(
                        "estimatedMinutes",
                        candidate.estimatedMinutes()
                );

                item.put(
                        "questionCount",
                        candidate.questionCount()
                );

                item.put(
                        "relevanceScore",
                        candidate.relevanceScore()
                );

                List<Map<String, Object>> points =
                        new ArrayList<>();

                for (var point :
                        candidate.matchedKnowledgePoints()
                                .stream()
                                .limit(10)
                                .toList()) {

                    Map<String, Object> pointItem =
                            new LinkedHashMap<>();

                    pointItem.put(
                            "knowledgePointId",
                            point.knowledgePointId()
                    );

                    pointItem.put(
                            "title",
                            point.title()
                    );

                    pointItem.put(
                            "masteryRate",
                            point.masteryRate()
                    );

                    pointItem.put(
                            "masteryStatus",
                            point.masteryStatus()
                    );

                    pointItem.put(
                            "targetDifficulty",
                            point.targetDifficulty()
                    );

                    points.add(pointItem);
                }

                item.put(
                        "matchedKnowledgePoints",
                        points
                );

                candidateItems.add(item);
            }

            body.put(
                    "candidates",
                    candidateItems
            );

            String requestBody =
                    objectMapper.writeValueAsString(body);

            HttpRequest request =
                    HttpRequest.newBuilder()

                            .version(
                                    HttpClient.Version.HTTP_1_1
                            )

                            .uri(
                                    URI.create(
                                            serviceUrl
                                            + "/internal/exercises/recommend"
                                    )
                            )

                            .timeout(
                                    Duration.ofSeconds(35)
                            )

                            .header(
                                    "Content-Type",
                                    "application/json"
                            )

                            .header(
                                    "Accept",
                                    "application/json"
                            )

                            .header(
                                    "X-Internal-Key",
                                    internalKey
                            )

                            .POST(
                                    HttpRequest.BodyPublishers.ofString(
                                            requestBody,
                                            StandardCharsets.UTF_8
                                    )
                            )

                            .build();

            HttpResponse<String> response =
                    httpClient.send(
                            request,
                            HttpResponse.BodyHandlers.ofString(
                                    StandardCharsets.UTF_8
                            )
                    );

            if (response.statusCode() != 200) {

                throw new BusinessException(
                        502,
                        "AI练习推荐服务调用失败"
                );
            }

            JsonNode root =
                    objectMapper.readTree(
                            response.body()
                    );

            JsonNode recommendationsNode =
                    root.get("recommendations");

            if (recommendationsNode == null
                    || !recommendationsNode.isArray()) {

                throw new BusinessException(
                        502,
                        "AI练习推荐结果格式不正确"
                );
            }

            List<Recommendation> result =
                    new ArrayList<>();

            Set<String> seenIds =
                    new HashSet<>();

            for (JsonNode item : recommendationsNode) {

                JsonNode idNode =
                        item.get("exerciseId");

                JsonNode reasonNode =
                        item.get("reason");

                if (idNode == null
                        || !idNode.isString()
                        || reasonNode == null
                        || !reasonNode.isString()) {
                    continue;
                }

                String exerciseId =
                        idNode.asString().trim();

                String reason =
                        reasonNode.asString().trim();

                Recommendation original =
                        candidateMap.get(exerciseId);

                // 不接受候选集合之外的练习。
                if (original == null
                        || reason.isBlank()
                        || seenIds.contains(exerciseId)) {
                    continue;
                }

                if (reason.length() > 500) {
                    reason = reason.substring(0, 500);
                }

                /*
                 * 所有真实业务数据仍然使用Java查询结果。
                 *
                 * AI只决定推荐顺序和推荐理由，
                 * 不允许修改练习难度、时长和掌握率。
                 */
                result.add(
                        new Recommendation(

                                original.exerciseId(),

                                original.courseId(),

                                original.courseName(),

                                original.title(),

                                original.description(),

                                original.difficulty(),

                                original.estimatedMinutes(),

                                original.questionCount(),

                                original.relevanceScore(),

                                original.recommendationLevel(),

                                reason,

                                original.matchedKnowledgePoints()
                        )
                );

                seenIds.add(exerciseId);

                if (result.size() >= maxRecommendations) {
                    break;
                }
            }

            if (result.isEmpty()) {

                throw new BusinessException(
                        502,
                        "AI未生成有效的练习推荐"
                );
            }

            return List.copyOf(result);

        } catch (InterruptedException e) {

            Thread.currentThread().interrupt();

            throw new BusinessException(
                    503,
                    "AI练习推荐请求被中断"
            );

        } catch (IOException e) {

            throw new BusinessException(
                    502,
                    "无法连接AI练习推荐服务"
            );
        }
    }
}
