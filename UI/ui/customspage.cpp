#include "customspage.h"
#include "productindexdialog.h"
#include "pythonruntime.h"

#include <QCheckBox>
#include <QComboBox>
#include <QDesktopServices>
#include <QDialog>
#include <QDialogButtonBox>
#include <QDir>
#include <QFile>
#include <QFileDialog>
#include <QFileInfo>
#include <QGridLayout>
#include <QHeaderView>
#include <QJsonDocument>
#include <QLabel>
#include <QLineEdit>
#include <QMessageBox>
#include <QPlainTextEdit>
#include <QPushButton>
#include <QProcessEnvironment>
#include <QSaveFile>
#include <QSignalBlocker>
#include <QTabWidget>
#include <QTableWidget>
#include <QUrl>
#include <QVBoxLayout>

namespace {

QTableWidget *makeTable(const QStringList &headers, int stretchedColumn = -1)
{
    auto *table = new QTableWidget(0, headers.size());
    table->setHorizontalHeaderLabels(headers);
    table->setEditTriggers(QAbstractItemView::NoEditTriggers);
    table->setSelectionBehavior(QAbstractItemView::SelectRows);
    table->setSelectionMode(QAbstractItemView::SingleSelection);
    table->setAlternatingRowColors(true);
    table->setShowGrid(false);
    table->verticalHeader()->hide();
    table->verticalHeader()->setDefaultSectionSize(34);
    table->horizontalHeader()->setSectionResizeMode(QHeaderView::ResizeToContents);
    if (stretchedColumn >= 0)
        table->horizontalHeader()->setSectionResizeMode(stretchedColumn, QHeaderView::Stretch);
    return table;
}

void fillRow(QTableWidget *table, int row, const QStringList &values)
{
    for (int column = 0; column < values.size(); ++column) {
        auto *item = new QTableWidgetItem(values.at(column));
        item->setToolTip(values.at(column));
        table->setItem(row, column, item);
    }
}

QString value(const QJsonObject &object, const QString &key)
{
    return object.value(key).toVariant().toString();
}

QString joined(const QJsonValue &array, const QString &separator)
{
    QStringList entries;
    for (const QJsonValue &item : array.toArray())
        entries.append(item.toString());
    return entries.join(separator);
}

void displayPath(QLineEdit *edit, const QString &path)
{
    edit->setText(QDir::toNativeSeparators(path));
    edit->setToolTip(edit->text());
    edit->setCursorPosition(edit->text().size());
}

QString pathOf(QLineEdit *edit)
{
    return QDir::fromNativeSeparators(edit->text());
}

QComboBox *makeChoice(const QString &prompt)
{
    auto *choice = new QComboBox;
    choice->addItem(prompt);
    choice->setMinimumContentsLength(8);
    return choice;
}

void openPath(QWidget *parent, const QString &path)
{
    if (!QFileInfo::exists(path) || !QDesktopServices::openUrl(QUrl::fromLocalFile(path)))
        QMessageBox::warning(parent, QObject::tr("无法打开"), QDir::toNativeSeparators(path));
}

void showDetails(QWidget *parent, const QString &title, const QString &description, QTableWidget *table)
{
    QDialog dialog(parent);
    dialog.setWindowTitle(title);
    dialog.resize(960, 460);
    auto *layout = new QVBoxLayout(&dialog);
    auto *label = new QLabel(description);
    label->setTextFormat(Qt::PlainText);
    label->setWordWrap(true);
    layout->addWidget(label);
    layout->addWidget(table, 1);
    auto *buttons = new QDialogButtonBox(QDialogButtonBox::Close);
    QObject::connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
    layout->addWidget(buttons);
    dialog.exec();
}

}

CustomsPage::CustomsPage(QWidget *parent)
    : QWidget(parent)
{
    auto *layout = new QVBoxLayout(this);
    layout->setContentsMargins(0, 0, 0, 0);
    layout->setSpacing(9);

    paths_ = new QWidget(this);
    auto *grid = new QGridLayout(paths_);
    grid->setContentsMargins(0, 0, 0, 0);
    grid->setColumnStretch(1, 1);
    const auto addPath = [this, grid](int row, const QString &caption, const QString &name,
                                     const QString &placeholder, auto onBrowse) {
        auto *edit = new QLineEdit;
        edit->setObjectName(name);
        edit->setReadOnly(true);
        edit->setPlaceholderText(placeholder);
        auto *label = new QLabel(caption);
        label->setBuddy(edit);
        auto *browse = new QPushButton(tr("选择…"));
        browse->setAccessibleName(caption);
        grid->addWidget(label, row, 0);
        if (row == 1 || row == 2) {
            grid->addWidget(edit, row, 1);
            grid->addWidget(browse, row, 2);
        } else {
            grid->addWidget(edit, row, 1, 1, 2);
            grid->addWidget(browse, row, 3, Qt::AlignRight);
        }
        connect(browse, &QPushButton::clicked, this, onBrowse);
        return edit;
    };
    scanPath_ = addPath(0, tr("扫码装箱表"), QStringLiteral("customsScanPath"), tr("请选择本批的装箱表"),
                        [this] { emit scanRequested(); });
    amazonPath_ = addPath(1, tr("001 Amazon 结果"), QStringLiteral("customsAmazonPath"), tr("请选择本批的 Amazon 结果表"), [this] {
        const QString current = pathOf(amazonPath_);
        const QString initial = current.isEmpty() ? root_ : QFileInfo(current).absolutePath();
        const QString path = QFileDialog::getOpenFileName(this, tr("选择 001 Amazon 结果表"), initial,
                                                           tr("Excel 工作簿 (*.xlsx)"));
        if (!path.isEmpty())
            emit amazonSelected(path);
    });
    auto *runAmazonButton = new QPushButton(tr("启动 001 创建货件"));
    runAmazonButton->setObjectName(QStringLiteral("customsRunAmazonButton"));
    grid->addWidget(runAmazonButton, 1, 3);
    connect(runAmazonButton, &QPushButton::clicked, this, &CustomsPage::amazonAutomationRequested);
    indexPath_ = addPath(2, tr("产品索引表"), QStringLiteral("customsIndexPath"), tr("请选择产品索引表"), [this] {
        const QString current = pathOf(indexPath_);
        const QString path = QFileDialog::getOpenFileName(this, tr("选择产品索引表"),
                                                           current.isEmpty() ? root_ : current, tr("Excel 工作簿 (*.xlsx)"));
        if (!path.isEmpty() && path != current) {
            displayPath(indexPath_, path);
            clearInspection();
        }
    });
    indexBookButton_ = new QPushButton(tr("查看 / 更新索引"));
    indexBookButton_->setObjectName(QStringLiteral("openProductIndexButton"));
    grid->addWidget(indexBookButton_, 2, 3);
    connect(indexBookButton_, &QPushButton::clicked, this, [this] {
        ProductIndexDialog dialog(python_, root_, pathOf(indexPath_), this);
        connect(&dialog, &ProductIndexDialog::indexUpdated, this, &CustomsPage::clearInspection);
        dialog.exec();
    });
    outputParent_ = addPath(3, tr("输出位置"), QStringLiteral("customsOutputParent"), tr("请选择生成文件的位置"), [this] {
        const QString current = pathOf(outputParent_);
        const QString path = QFileDialog::getExistingDirectory(this, tr("选择输出位置"),
                                                               QDir(current).exists() ? current : root_);
        if (!path.isEmpty() && path != current) {
            displayPath(outputParent_, path);
            clearPreview();
            tabs_->setCurrentIndex(0);
            setStatus(tr("输出位置已变更。请重新预览。"));
        }
    });
    layout->addWidget(paths_);

    auto *actions = new QHBoxLayout;
    inspectButton_ = new QPushButton(tr("逐票核对"));
    inspectButton_->setObjectName(QStringLiteral("customsInspectButton"));
    previewButton_ = new QPushButton(tr("生成预览"));
    previewButton_->setObjectName(QStringLiteral("customsPreviewButton"));
    generateButton_ = new QPushButton(tr("确认并生成"));
    generateButton_->setObjectName(QStringLiteral("customsGenerateButton"));
    logButton_ = new QPushButton(tr("处理详情"));
    skipCustoms_ = new QCheckBox(tr("本批无需报关"));
    skipCustoms_->setObjectName(QStringLiteral("skipCustomsCheckBox"));
    actions->addWidget(inspectButton_);
    actions->addWidget(previewButton_);
    actions->addWidget(generateButton_);
    actions->addStretch(1);
    actions->addWidget(skipCustoms_);
    actions->addWidget(logButton_);
    layout->addLayout(actions);

    status_ = new QLabel;
    status_->setObjectName(QStringLiteral("customsStatus"));
    status_->setWordWrap(true);
    status_->setTextFormat(Qt::PlainText);
    status_->setTextInteractionFlags(Qt::TextSelectableByMouse);
    layout->addWidget(status_);

    tabs_ = new QTabWidget;
    tabs_->setObjectName(QStringLiteral("customsTabs"));
    layout->addWidget(tabs_, 1);
    const auto addTab = [this](const QString &title, QTableWidget *table, QPushButton *button, QPushButton *extra = nullptr) {
        auto *page = new QWidget;
        auto *tabLayout = new QVBoxLayout(page);
        tabLayout->setContentsMargins(8, 8, 8, 8);
        tabLayout->addWidget(table, 1);
        auto *footer = new QHBoxLayout;
        footer->addWidget(button);
        if (extra)
            footer->addWidget(extra);
        footer->addStretch(1);
        tabLayout->addLayout(footer);
        tabs_->addTab(page, title);
    };
    shipmentsTable_ = makeTable({tr("FBA 货件"), tr("目的仓"), tr("箱 / 件"), tr("索引核对"),
                                 tr("派送方式"), tr("报关分组")}, 3);
    shipmentsTable_->setObjectName(QStringLiteral("customsShipments"));
    indexDetailsButton_ = new QPushButton(tr("查看本票索引明细"));
    addTab(tr("FBA 索引"), shipmentsTable_, indexDetailsButton_);

    groupsTable_ = makeTable({tr("分组"), tr("FBA 货件"), tr("箱 / 件"), tr("申报项数")}, 1);
    groupsTable_->setObjectName(QStringLiteral("customsGroups"));
    groupDetailsButton_ = new QPushButton(tr("查看本组申报项"));
    draftPreviewButton_ = new QPushButton(tr("预览本组草单"));
    draftPreviewButton_->setObjectName(QStringLiteral("customsDraftPreviewButton"));
    addTab(tr("分组预览"), groupsTable_, groupDetailsButton_, draftPreviewButton_);

    filesTable_ = makeTable({tr("文件类型"), tr("分组"), tr("文件")}, 2);
    filesTable_->setObjectName(QStringLiteral("customsFiles"));
    openOutputButton_ = new QPushButton(tr("打开输出目录"));
    addTab(tr("生成文件"), filesTable_, openOutputButton_);

    connect(inspectButton_, &QPushButton::clicked, this, [this] { start(Action::Inspect); });
    connect(previewButton_, &QPushButton::clicked, this, [this] { start(Action::Preview); });
    connect(generateButton_, &QPushButton::clicked, this, [this] {
        if (previewToken_.isEmpty() || !generateButton_->isEnabled())
            return;
        const auto answer = QMessageBox::question(
            this, tr("确认生成报关文件"),
            tr("按当前预览生成 %1 个报关分组。\n请确认每票 FBA 的报关分组和各组申报项。")
                .arg(groups_.size()), QMessageBox::Yes | QMessageBox::No, QMessageBox::No);
        if (answer == QMessageBox::Yes)
            start(Action::Generate);
    });
    connect(indexDetailsButton_, &QPushButton::clicked, this, &CustomsPage::showShipmentDetails);
    connect(groupDetailsButton_, &QPushButton::clicked, this, &CustomsPage::showGroupDetails);
    connect(draftPreviewButton_, &QPushButton::clicked, this, &CustomsPage::showDraftPreview);
    connect(skipCustoms_, &QCheckBox::toggled, this, [this](bool checked) {
        if (checked)
            setStatus(tr("本批已跳过报关。可继续登记领星装箱资料和物流文件。"));
        else
            clearInspection();
    });
    connect(shipmentsTable_, &QTableWidget::itemSelectionChanged, this, &CustomsPage::refreshControls);
    connect(groupsTable_, &QTableWidget::itemSelectionChanged, this, &CustomsPage::refreshControls);
    connect(shipmentsTable_, &QTableWidget::cellDoubleClicked, this, [this](int, int column) {
        if (column < 4)
            showShipmentDetails();
    });
    connect(groupsTable_, &QTableWidget::cellDoubleClicked, this, &CustomsPage::showGroupDetails);
    connect(filesTable_, &QTableWidget::cellDoubleClicked, this, [this](int row, int) {
        if (const auto *file = filesTable_->item(row, 2))
            openPath(this, file->data(Qt::UserRole).toString());
    });
    connect(openOutputButton_, &QPushButton::clicked, this, [this] { openPath(this, outputPath_); });
    connect(logButton_, &QPushButton::clicked, this, [this] {
        QDialog dialog(this);
        dialog.setWindowTitle(tr("报关处理详情"));
        dialog.resize(760, 460);
        auto *dialogLayout = new QVBoxLayout(&dialog);
        auto *log = new QPlainTextEdit(log_);
        log->setReadOnly(true);
        dialogLayout->addWidget(log);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Close);
        connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
        dialogLayout->addWidget(buttons);
        dialog.exec();
    });
    QProcessEnvironment environment = QProcessEnvironment::systemEnvironment();
    environment.insert(QStringLiteral("PYTHONIOENCODING"), QStringLiteral("utf-8"));
    process_.setProcessEnvironment(environment);
    connect(&process_, &QProcess::finished, this, &CustomsPage::finish);
    connect(&process_, &QProcess::errorOccurred, this, [this](QProcess::ProcessError error) {
        if (error == QProcess::FailedToStart)
            finish(1, QProcess::CrashExit);
    });
    clearInspection();
}

CustomsPage::~CustomsPage()
{
    process_.disconnect(this);
    if (process_.state() != QProcess::NotRunning) {
        process_.kill();
        process_.waitForFinished(1000);
    }
}

void CustomsPage::setContext(const QString &python, const QString &root, const QString &scan,
                             const QString &mode, const QString &amazon, const QString &defaultIndex)
{
    if (busy())
        return;

    const bool rootChanged = root_ != root;
    const bool defaultIndexChanged = defaultIndex_ != defaultIndex;
    const bool batchChanged = rootChanged || mode_ != mode || pathOf(scanPath_) != scan || pathOf(amazonPath_) != amazon;
    const bool inputChanged = batchChanged || python_ != python || defaultIndexChanged;
    if (batchChanged) {
        const QSignalBlocker blocker(skipCustoms_);
        skipCustoms_->setChecked(false);
    }
    python_ = python;
    root_ = root;
    mode_ = mode;
    defaultIndex_ = defaultIndex;
    displayPath(scanPath_, scan);
    displayPath(amazonPath_, amazon);
    if (rootChanged || defaultIndexChanged)
        displayPath(indexPath_, defaultIndex_);
    if (rootChanged)
        displayPath(outputParent_, root.isEmpty() ? QString() : QDir(root).filePath(QStringLiteral("发货/报关输出")));
    if (inputChanged)
        clearInspection();
    else
        refreshControls();
}

void CustomsPage::invalidateIndex(const QString &index)
{
    if (!index.isEmpty() && QFileInfo(pathOf(indexPath_)) == QFileInfo(index))
        clearInspection();
}

void CustomsPage::setAvailable(bool available)
{
    available_ = available;
    refreshControls();
}

bool CustomsPage::busy() const
{
    return action_ != Action::Idle;
}

bool CustomsPage::skipsCustoms() const
{
    return skipCustoms_->isChecked();
}

QString CustomsPage::stageStatus() const
{
    if (skipsCustoms())
        return tr("本批已跳过报关");
    switch (action_) {
    case Action::Inspect: return tr("核对中");
    case Action::Preview: return tr("预览生成中");
    case Action::Generate: return tr("文件生成中");
    case Action::Idle: break;
    }
    if (!outputPath_.isEmpty())
        return tr("已生成");
    if (!previewToken_.isEmpty())
        return tr("待确认生成");
    if (!shipments_.isEmpty())
        return canPreview_ ? tr("待确认分组") : tr("待修正资料");
    return tr("待逐票核对");
}

void CustomsPage::refreshControls()
{
    const bool ready = available_ && !busy();
    const bool customsReady = ready && !skipsCustoms();
    const bool pathsSelected = !pathOf(scanPath_).isEmpty() && !pathOf(amazonPath_).isEmpty()
        && !pathOf(indexPath_).isEmpty();
    paths_->setEnabled(ready);
    indexBookButton_->setEnabled(ready && !pathOf(indexPath_).isEmpty() && !python_.isEmpty() && !root_.isEmpty());
    skipCustoms_->setEnabled(ready && !pathOf(amazonPath_).isEmpty() && outputPath_.isEmpty());
    shipmentsTable_->setEnabled(!busy() && !skipsCustoms());
    inspectButton_->setEnabled(customsReady && pathsSelected);
    previewButton_->setEnabled(customsReady && canPreview_ && !shipments_.isEmpty()
                               && delivery().size() == shipments_.size());
    generateButton_->setEnabled(customsReady && !previewToken_.isEmpty() && outputPath_.isEmpty());
    indexDetailsButton_->setEnabled(!busy() && shipmentsTable_->currentRow() >= 0);
    const int selectedGroup = groupsTable_->currentRow();
    groupDetailsButton_->setEnabled(!busy() && selectedGroup >= 0);
    draftPreviewButton_->setEnabled(!busy() && selectedGroup >= 0 && selectedGroup < groups_.size()
        && !groups_.at(selectedGroup).toObject().value(QStringLiteral("draft_sheets")).toArray().isEmpty());
    openOutputButton_->setEnabled(!busy() && !outputPath_.isEmpty());
    logButton_->setEnabled(!busy() && !log_.isEmpty());
    tabs_->setTabEnabled(1, !groups_.isEmpty());
    tabs_->setTabEnabled(2, !outputPath_.isEmpty());
}

void CustomsPage::clearInspection()
{
    canPreview_ = false;
    inspectionToken_.clear();
    shipments_ = QJsonArray();
    shipmentsTable_->setRowCount(0);
    clearPreview();
    tabs_->setCurrentIndex(0);
    setStatus(skipsCustoms() ? tr("本批已跳过报关。可继续登记领星装箱资料和物流文件。")
                            : tr("可启动 001 创建货件，或选择已有结果后逐票核对。有多票 FBA 时，请将 004 装箱资料或 FBA 箱标 PDF 放在结果表旁。"));
}

void CustomsPage::clearPreview()
{
    previewToken_.clear();
    groups_ = QJsonArray();
    groupsTable_->setRowCount(0);
    filesTable_->setRowCount(0);
    outputPath_.clear();
    log_.clear();
    refreshControls();
    emit statusChanged();
}

QJsonObject CustomsPage::delivery() const
{
    QJsonObject choices;
    for (int row = 0; row < shipmentsTable_->rowCount(); ++row) {
        const auto *method = qobject_cast<QComboBox *>(shipmentsTable_->cellWidget(row, 4));
        const auto *group = qobject_cast<QComboBox *>(shipmentsTable_->cellWidget(row, 5));
        if (method && group && method->currentIndex() > 0 && group->currentIndex() > 0) {
            choices.insert(shipmentsTable_->item(row, 0)->text(), QJsonObject{
                {QStringLiteral("method"), method->currentData().toString()},
                {QStringLiteral("separate"), group->currentData().toBool()}
            });
        }
    }
    return choices;
}

void CustomsPage::start(Action action)
{
    if (!available_ || busy() || skipsCustoms())
        return;

    if (python_.isEmpty() || !QFileInfo(root_).isDir()) {
        setStatus(tr("请先在工作环境中配置 Python 和刷仓库源码目录。"));
        return;
    }
    if (!scratch_.isValid()) {
        setStatus(tr("无法创建临时工作目录。请检查系统临时目录的写入权限。"));
        return;
    }

    const QString worker = scratch_.filePath(QStringLiteral("customs_workbench.py"));
    if (!QFileInfo::exists(worker) && !QFile::copy(QStringLiteral(":/customs/customs_workbench.py"), worker)) {
        setStatus(tr("无法准备报关处理程序。"));
        return;
    }
    const QJsonObject request{
        {QStringLiteral("root"), root_},
        {QStringLiteral("scan"), pathOf(scanPath_)},
        {QStringLiteral("amazon"), pathOf(amazonPath_)},
        {QStringLiteral("index"), pathOf(indexPath_)},
        {QStringLiteral("mode"), mode_},
        {QStringLiteral("output_dir"), pathOf(outputParent_)},
        {QStringLiteral("delivery"), delivery()},
        {QStringLiteral("inspection_token"), inspectionToken_},
        {QStringLiteral("preview_token"), previewToken_}
    };
    QSaveFile requestFile(scratch_.filePath(QStringLiteral("request.json")));
    const QByteArray content = QJsonDocument(request).toJson(QJsonDocument::Compact);
    if (!requestFile.open(QIODevice::WriteOnly) || requestFile.write(content) != content.size()
        || !requestFile.commit()) {
        setStatus(tr("无法保存本次报关处理请求。"));
        return;
    }

    log_.clear();
    QString command;
    switch (action) {
    case Action::Inspect:
        clearInspection();
        command = QStringLiteral("inspect");
        break;
    case Action::Preview:
        clearPreview();
        command = QStringLiteral("preview");
        break;
    case Action::Generate:
        command = QStringLiteral("generate");
        break;
    case Action::Idle:
        return;
    }
    action_ = action;
    setStatus(stageStatus() + tr("，请稍候。"));
    emit busyChanged();

    process_.setWorkingDirectory(root_);
    process_.start(python_, pythonCommand({worker, command, QStringLiteral("--request"), requestFile.fileName()}));
}

void CustomsPage::finish(int exitCode, QProcess::ExitStatus exitStatus)
{
    if (!busy())
        return;
    const QByteArray output = process_.readAllStandardOutput();
    log_ = QString::fromUtf8(process_.readAllStandardError()).trimmed();
    const QJsonObject result = QJsonDocument::fromJson(output).object();
    const Action completed = action_;
    action_ = Action::Idle;
    if (exitStatus != QProcess::NormalExit || exitCode != 0 || !result.value(QStringLiteral("ok")).toBool()) {
        QString reason = result.value(QStringLiteral("error")).toString();
        if (reason.isEmpty())
            reason = result.value(QStringLiteral("message")).toString();
        if (reason.isEmpty())
            reason = exitStatus == QProcess::CrashExit
                ? tr("Python 无法运行：%1").arg(process_.errorString())
                : tr("报关处理失败。请查看处理详情。");
        if (result.value(QStringLiteral("reinspect")).toBool()) {
            const QString errorLog = log_;
            clearInspection();
            log_ = errorLog;
        } else if (completed == Action::Generate) {
            previewToken_.clear();
            groups_ = QJsonArray();
            groupsTable_->setRowCount(0);
            tabs_->setCurrentIndex(0);
        }
        if (!output.isEmpty() && result.isEmpty())
            log_ += QStringLiteral("\n") + QString::fromUtf8(output).trimmed();
        log_ = log_.isEmpty() ? reason : reason + QStringLiteral("\n\n") + log_;
        setStatus(reason.section(QLatin1Char('\n'), 0, 0));
    } else {
        switch (completed) {
        case Action::Inspect: showShipments(result); break;
        case Action::Preview: showGroups(result); break;
        case Action::Generate: showFiles(result); break;
        case Action::Idle: break;
        }
    }
    emit busyChanged();
}

void CustomsPage::setStatus(const QString &message)
{
    status_->setText(message);
    refreshControls();
    emit statusChanged();
}

void CustomsPage::showShipments(const QJsonObject &result)
{
    canPreview_ = result.value(QStringLiteral("can_generate")).toBool();
    inspectionToken_ = result.value(QStringLiteral("inspection_token")).toString();
    shipments_ = result.value(QStringLiteral("shipments")).toArray();
    shipmentsTable_->setRowCount(shipments_.size());
    for (int row = 0; row < shipments_.size(); ++row) {
        const QJsonObject shipment = shipments_.at(row).toObject();
        const QString issues = joined(shipment.value(QStringLiteral("issues")), QStringLiteral("\n"));
        fillRow(shipmentsTable_, row, {
            value(shipment, QStringLiteral("fba")), value(shipment, QStringLiteral("warehouse")),
            tr("%1 / %2").arg(value(shipment, QStringLiteral("boxes")), value(shipment, QStringLiteral("units"))),
            issues.isEmpty() ? tr("通过 · %1 SKU").arg(value(shipment, QStringLiteral("skus"))) : tr("待修正")
        });
        shipmentsTable_->item(row, 1)->setToolTip(value(shipment, QStringLiteral("address")));
        if (!issues.isEmpty())
            shipmentsTable_->item(row, 3)->setToolTip(issues);
        auto *method = makeChoice(tr("请选择"));
        method->addItem(tr("快递派"), QStringLiteral("快递派"));
        method->addItem(tr("卡派"), QStringLiteral("卡派"));
        auto *group = makeChoice(tr("请选择"));
        group->addItem(tr("同方式合并"), false);
        group->addItem(tr("单独报关"), true);
        shipmentsTable_->setCellWidget(row, 4, method);
        shipmentsTable_->setCellWidget(row, 5, group);
        const auto onChoice = [this] {
            clearPreview();
            setStatus(delivery().size() == shipments_.size()
                ? tr("已为所有货件选定分组，可以生成预览。")
                : tr("请逐票选择派送方式和报关分组。"));
        };
        connect(method, &QComboBox::currentIndexChanged, this, onChoice);
        connect(group, &QComboBox::currentIndexChanged, this, onChoice);
        method->setEnabled(canPreview_);
        group->setEnabled(canPreview_);
    }
    if (!shipments_.isEmpty())
        shipmentsTable_->selectRow(0);
    tabs_->setCurrentIndex(0);
    const QString issues = joined(result.value(QStringLiteral("issues")), QStringLiteral("\n"));
    if (!issues.isEmpty())
        log_ = log_.isEmpty() ? issues : issues + QStringLiteral("\n\n") + log_;
    if (canPreview_) {
        setStatus(tr("已核对 %1 票，分箱依据为%2。请逐票选择派送方式和报关分组。")
                      .arg(shipments_.size()).arg(value(result, QStringLiteral("allocation_source"))));
    } else {
        setStatus(tr("核对发现问题。查看本票索引明细或处理详情，修正资料后重新核对。"));
    }
}

void CustomsPage::showGroups(const QJsonObject &result)
{
    if (result.value(QStringLiteral("can_generate")).toBool())
        previewToken_ = result.value(QStringLiteral("preview_token")).toString();
    groups_ = result.value(QStringLiteral("groups")).toArray();
    groupsTable_->setRowCount(groups_.size());
    for (int row = 0; row < groups_.size(); ++row) {
        const QJsonObject group = groups_.at(row).toObject();
        fillRow(groupsTable_, row, {
            value(group, QStringLiteral("name")), joined(group.value(QStringLiteral("fbas")), QStringLiteral(", ")),
            tr("%1 / %2").arg(value(group, QStringLiteral("boxes")), value(group, QStringLiteral("units"))),
            QString::number(group.value(QStringLiteral("items")).toArray().size())
        });
    }
    if (!groups_.isEmpty())
        groupsTable_->selectRow(0);
    setStatus(previewToken_.isEmpty() ? tr("预览存在问题。请查看处理详情后重新核对。")
                                      : tr("已预览 %1 个报关分组。核对 FBA、箱件数及申报项后即可确认生成。")
                                            .arg(groups_.size()));
    if (!groups_.isEmpty())
        tabs_->setCurrentIndex(1);
}

void CustomsPage::showFiles(const QJsonObject &result)
{
    outputPath_ = result.value(QStringLiteral("output_dir")).toString();
    const QJsonArray files = result.value(QStringLiteral("files")).toArray();
    filesTable_->setRowCount(files.size());
    for (int row = 0; row < files.size(); ++row) {
        const QJsonObject file = files.at(row).toObject();
        const QString kind = value(file, QStringLiteral("kind"));
        QString label;
        if (kind == QStringLiteral("customs_draft"))
            label = tr("002 报关草单");
        else if (kind == QStringLiteral("customs_manifest"))
            label = tr("报关项号映射");
        else if (kind == QStringLiteral("sku_push"))
            label = tr("003 SKU 推送表");
        else if (kind == QStringLiteral("group_index"))
            label = tr("分派报关记录");
        else
            label = kind;
        const QString path = value(file, QStringLiteral("path"));
        fillRow(filesTable_, row, {label, value(file, QStringLiteral("group")), QFileInfo(path).fileName()});
        filesTable_->item(row, 2)->setToolTip(QDir::toNativeSeparators(path));
        filesTable_->item(row, 2)->setData(Qt::UserRole, path);
    }
    setStatus(tr("已生成 %1 个文件。可双击打开文件或打开输出目录。").arg(files.size()));
    tabs_->setCurrentIndex(2);
}

void CustomsPage::showShipmentDetails()
{
    const int row = shipmentsTable_->currentRow();
    if (row < 0 || row >= shipments_.size())
        return;
    const QJsonObject shipment = shipments_.at(row).toObject();
    const QJsonArray items = shipment.value(QStringLiteral("items")).toArray();
    auto *table = makeTable({tr("SKU"), tr("FNSKU"), tr("ASIN"), tr("件数"), tr("申报品名"),
                             tr("HS 编码"), tr("问题")}, 6);
    table->setRowCount(items.size());
    for (int index = 0; index < items.size(); ++index) {
        const QJsonObject item = items.at(index).toObject();
        fillRow(table, index, {value(item, QStringLiteral("sku")), value(item, QStringLiteral("fnsku")),
                               value(item, QStringLiteral("asin")), value(item, QStringLiteral("quantity")),
                               value(item, QStringLiteral("product_name")), value(item, QStringLiteral("hs_code")),
                               value(item, QStringLiteral("issue"))});
    }
    const QString issues = joined(shipment.value(QStringLiteral("issues")), QStringLiteral("\n"));
    const QString description = issues.isEmpty() ? tr("本票共 %1 个 SKU，索引核对通过。").arg(items.size()) : issues;
    showDetails(this, tr("%1 · 索引明细").arg(value(shipment, QStringLiteral("fba"))), description, table);
}

void CustomsPage::showGroupDetails()
{
    const int row = groupsTable_->currentRow();
    if (row < 0 || row >= groups_.size())
        return;
    const QJsonObject group = groups_.at(row).toObject();
    const QJsonArray items = group.value(QStringLiteral("items")).toArray();
    auto *table = makeTable({tr("申报项号"), tr("申报品名"), tr("HS 编码"), tr("件数"), tr("SKU")}, 4);
    table->setRowCount(items.size());
    for (int index = 0; index < items.size(); ++index) {
        const QJsonObject item = items.at(index).toObject();
        fillRow(table, index, {value(item, QStringLiteral("item_no")), value(item, QStringLiteral("product_name")),
                               value(item, QStringLiteral("hs_code")), value(item, QStringLiteral("quantity")),
                               joined(item.value(QStringLiteral("skus")), QStringLiteral(", "))});
    }
    showDetails(this, tr("%1 · 申报项").arg(value(group, QStringLiteral("name"))),
                tr("FBA 货件：%1").arg(joined(group.value(QStringLiteral("fbas")), QStringLiteral(", "))), table);
}


void CustomsPage::showDraftPreview()
{
    const int selectedGroup = groupsTable_->currentRow();
    if (selectedGroup < 0 || selectedGroup >= groups_.size())
        return;
    const QJsonObject group = groups_.at(selectedGroup).toObject();
    const QJsonArray sheets = group.value(QStringLiteral("draft_sheets")).toArray();
    if (sheets.isEmpty())
        return;

    QDialog dialog(this);
    dialog.setWindowTitle(tr("%1 · 草单预览").arg(value(group, QStringLiteral("name"))));
    dialog.resize(1080, 620);
    auto *layout = new QVBoxLayout(&dialog);
    auto *summary = new QLabel(tr("FBA 货件 %1 · %2 箱 / %3 件")
        .arg(joined(group.value(QStringLiteral("fbas")), QStringLiteral("、")),
             value(group, QStringLiteral("boxes")), value(group, QStringLiteral("units"))));
    summary->setTextFormat(Qt::PlainText);
    summary->setWordWrap(true);
    layout->addWidget(summary);
    auto *worksheets = new QTabWidget;
    worksheets->setObjectName(QStringLiteral("customsDraftSheets"));
    layout->addWidget(worksheets, 1);

    for (const QJsonValue &sheetValue : sheets) {
        const QJsonObject sheet = sheetValue.toObject();
        const QJsonArray rows = sheet.value(QStringLiteral("rows")).toArray();
        auto *page = new QWidget;
        auto *pageLayout = new QVBoxLayout(page);
        auto *table = new QTableWidget(rows.size(), rows.isEmpty() ? 0 : rows.at(0).toArray().size());
        table->setEditTriggers(QAbstractItemView::NoEditTriggers);
        table->verticalHeader()->setDefaultSectionSize(27);
        table->horizontalHeader()->setDefaultSectionSize(80);
        table->setHorizontalScrollMode(QAbstractItemView::ScrollPerPixel);
        for (int column = 0; column < table->columnCount(); ++column) {
            QString columnName;
            for (int position = column + 1; position > 0; position = (position - 1) / 26)
                columnName.prepend(QChar('A' + (position - 1) % 26));
            table->setHorizontalHeaderItem(column, new QTableWidgetItem(columnName));
        }
        for (int row = 0; row < rows.size(); ++row) {
            const QJsonArray cells = rows.at(row).toArray();
            const int count = qMin<qsizetype>(table->columnCount(), cells.size());
            for (int column = 0; column < count; ++column) {
                const QString text = cells.at(column).toString();
                if (text.isEmpty())
                    continue;
                auto *item = new QTableWidgetItem(text);
                item->setToolTip(text);
                table->setItem(row, column, item);
            }
        }
        for (const QJsonValue &mergeValue : sheet.value(QStringLiteral("merges")).toArray()) {
            const QJsonArray bounds = mergeValue.toArray();
            if (bounds.size() != 4)
                continue;
            const int firstRow = bounds.at(0).toInt();
            const int lastRow = bounds.at(1).toInt();
            const int firstColumn = bounds.at(2).toInt();
            const int lastColumn = bounds.at(3).toInt();
            if (firstRow >= 0 && firstColumn >= 0 && lastRow > firstRow && lastColumn > firstColumn
                && lastRow <= table->rowCount() && lastColumn <= table->columnCount()
                && (lastRow - firstRow > 1 || lastColumn - firstColumn > 1)) {
                table->setSpan(firstRow, firstColumn, lastRow - firstRow, lastColumn - firstColumn);
            }
        }
        if (sheet.value(QStringLiteral("truncated")).toBool())
            pageLayout->addWidget(new QLabel(tr("当前仅显示表格的一部分。生成的 Excel 保留全部内容。")));
        pageLayout->addWidget(table, 1);
        worksheets->addTab(page, value(sheet, QStringLiteral("name")));
    }

    auto *close = new QDialogButtonBox(QDialogButtonBox::Close);
    connect(close, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
    layout->addWidget(close);
    dialog.exec();
}
